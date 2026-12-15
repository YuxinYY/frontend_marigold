"""Brain transport and process-local account links. Never invokes AWS directly.

One Open WebUI server process is supported for this MVP. Restart/expiry requires
relinking; passwords, refresh tokens and approval signatures are never persisted.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import math
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

APP_NAMES = {'camrie': 'CAMRIE', 'mroptimum': 'MR Optimum'}
MAX_RESPONSE = 2 * 1024 * 1024


class AdapterError(Exception):
    def __init__(self, code: str, status: int = 400):
        self.code, self.status = code, status
        super().__init__(code)


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class LinkRequest(Strict):
    email: str = Field(min_length=3, max_length=320)
    password: SecretStr = Field(min_length=1, max_length=1024)


class PageContext(Strict):
    appId: Literal['central', 'camrie', 'mroptimum']
    page: Literal['setup', 'jobs', 'results', 'admin']
    setup: dict[str, Any] = Field(default_factory=dict)
    setupRevision: int | None = Field(default=None, ge=0)
    selectedFileIds: list[str] = Field(default_factory=list, max_length=100)
    computingUnitId: str | None = Field(default=None, max_length=200)
    jobId: str | None = None
    workflowId: str | None = None
    correctionProposalId: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    resubmissionPlanId: str | None = None
    resubmissionSourceJobId: str | None = None

    @field_validator('jobId', 'workflowId', 'resubmissionPlanId', 'resubmissionSourceJobId')
    @classmethod
    def uuid_field(cls, value):
        if value is not None:
            return str(UUID(value))
        return value


class ChatRequest(Strict):
    message: str = Field(min_length=1, max_length=8000)
    sessionId: str = Field(min_length=1, max_length=128)
    context: PageContext
    approvalRef: str | None = None

    @field_validator('message', 'sessionId')
    @classmethod
    def not_blank(cls, value):
        if not value.strip():
            raise ValueError('must not be blank')
        return value


class ApprovalRequest(Strict):
    action: Literal['submit_camrie_simulation', 'submit_mroptimum_job', 'apply_setup_correction', 'resubmit_job']
    sessionId: str = Field(min_length=1, max_length=128)
    context: PageContext
    # For correction this is the proposed corrected setup, while context.setup
    # remains the ORIGINAL page snapshot. For submission they must be identical.
    setup: dict[str, Any]


@dataclass
class Grant:
    action: str
    session_id: str
    context: dict
    proof: dict = field(repr=False)
    expires_at: float = 0


@dataclass
class Connection:
    user_id: str = field(repr=False)
    token: str = field(repr=False)
    expires_at: float = 0
    grants: dict[str, Grant] = field(default_factory=dict, repr=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


class BrainAdapter:
    def __init__(self, base_url: str | None = None, transport=None):
        self.base_url = (base_url if base_url is not None else os.getenv('CLOUDMR_BRAIN_API_URL', '')).rstrip('/')
        if self.base_url:
            url = urlsplit(self.base_url)
            if url.scheme != 'https' or not url.hostname or url.username or url.password or url.query or url.fragment:
                raise ValueError('CLOUDMR_BRAIN_API_URL must be an HTTPS API base URL')
        if self.base_url and int(os.getenv('UVICORN_WORKERS', '1')) != 1:
            raise ValueError('Process-local Brain links require UVICORN_WORKERS=1')
        self.transport = transport
        self.connections: dict[str, Connection] = {}

    def _connection(self, owner: str) -> Connection:
        conn = self.connections.get(owner)
        if conn is None or conn.expires_at <= time.time() + 15:
            self.connections.pop(owner, None)
            raise AdapterError('brain_account_not_linked_or_expired', 401)
        return conn

    async def _request(self, method, path, *, token=None, body=None, params=None):
        if not self.base_url:
            raise AdapterError('brain_adapter_not_configured', 503)
        headers = {'Accept': 'application/json'}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        try:
            # No retries or redirects: an uncertain modifying request must not run twice.
            async with httpx.AsyncClient(
                transport=self.transport, timeout=httpx.Timeout(85, connect=5), follow_redirects=False
            ) as client:
                async with client.stream(
                    method, self.base_url + path, headers=headers, json=body, params=params
                ) as reply:
                    if reply.status_code >= 300:
                        if reply.status_code == 401:
                            self.connections = {k: v for k, v in self.connections.items() if v.token != token}
                            raise AdapterError('brain_authentication_failed', 401)
                        raise AdapterError(
                            'brain_http_' + str(reply.status_code),
                            reply.status_code if 400 <= reply.status_code < 500 else 502,
                        )
                    raw = bytearray()
                    async for chunk in reply.aiter_bytes():
                        raw.extend(chunk)
                        if len(raw) > MAX_RESPONSE:
                            raise AdapterError('brain_response_too_large', 502)
                    try:
                        return json.loads(raw)
                    except (ValueError, UnicodeError):
                        raise AdapterError('invalid_brain_response', 502) from None
        except httpx.HTTPError:
            raise AdapterError(
                'brain_request_outcome_unknown_check_jobs_before_retry' if method == 'POST' else 'brain_unavailable',
                502,
            ) from None

    async def link(self, owner: str, form: LinkRequest):
        data = await self._request(
            'POST', '/api/auth/login', body={'email': form.email, 'password': form.password.get_secret_value()}
        )
        try:
            token = data['id_token']
            payload = token.split('.')[1]
            # This token came directly from configured Brain login over HTTPS,
            # not from a client-supplied JWT. Brain verifies it on every API call.
            claims = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
            user = claims.get('custom:userId') or claims.get('username') or claims.get('sub') or claims.get('email')
            expires = float(claims['exp'])
            if not isinstance(user, str) or not user or not math.isfinite(expires) or expires <= time.time() + 15:
                raise ValueError()
        except (KeyError, TypeError, ValueError, IndexError):
            raise AdapterError('invalid_brain_login_response', 502) from None
        # Expired links are discarded; cap memory usage for this single-process MVP.
        self.connections = {k: v for k, v in self.connections.items() if v.expires_at > time.time()}
        if owner not in self.connections and len(self.connections) >= 1000:
            raise AdapterError('adapter_session_capacity', 503)
        self.connections[owner] = Connection(user_id=user, token=token, expires_at=expires)
        return {'linked': True, 'expiresAt': expires}

    def status(self, owner):
        try:
            conn = self._connection(owner)
            return {'configured': bool(self.base_url), 'linked': True, 'expiresAt': conn.expires_at}
        except AdapterError:
            return {'configured': bool(self.base_url), 'linked': False}

    def unlink(self, owner):
        self.connections.pop(owner, None)
        return {'linked': False}

    @staticmethod
    def _bounded(value):
        try:
            raw = json.dumps(value, allow_nan=False).encode()
        except (ValueError, TypeError):
            raise AdapterError('invalid_request_json') from None
        if len(raw) > 128 * 1024:
            raise AdapterError('request_too_large', 413)

    @staticmethod
    def _check_approval_proof(body, data):
        proof = data.get('approval') if isinstance(data, dict) else None
        if (
            not isinstance(proof, dict)
            or proof.get('action') != body['action']
            or proof.get('userId') != body['userId']
            or not isinstance(proof.get('expiresAt'), int)
            or not isinstance(proof.get('signature'), str)
        ):
            raise AdapterError('invalid_brain_approval', 502)
        bound = {k: body[k] for k in ('action', 'userId', 'setupRevision', 'setup', 'computingUnitId')}
        if 'fileIds' in body:
            bound['fileIds'] = sorted(body['fileIds'])
        expected = hashlib.sha256(
            json.dumps(bound, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()
        ).hexdigest()
        if proof.get('payloadHash') != expected:
            raise AdapterError('brain_approval_payload_mismatch', 502)
        if proof['expiresAt'] <= time.time():
            raise AdapterError('brain_approval_expired', 502)
        return proof

    async def approve(self, owner, form: ApprovalRequest):
        conn = self._connection(owner)
        context = form.context.model_dump(exclude_none=True)
        self._bounded(form.model_dump())
        expected_app = {
            'submit_camrie_simulation': 'camrie',
            'submit_mroptimum_job': 'mroptimum',
            'apply_setup_correction': 'mroptimum',
        }.get(form.action)
        if form.context.page != 'setup' or (expected_app and form.context.appId != expected_app):
            raise AdapterError('approval_not_available_for_this_page')
        if form.action.startswith('submit_') and form.setup != form.context.setup:
            raise AdapterError('approval_setup_mismatch')
        if form.action == 'apply_setup_correction' and not form.context.correctionProposalId:
            raise AdapterError('correction_proposal_required')
        if form.action == 'resubmit_job' and not form.context.resubmissionPlanId:
            raise AdapterError('resubmission_plan_required')
        body = {
            'action': form.action,
            'userId': conn.user_id,
            'setup': form.setup,
            'computingUnitId': form.context.computingUnitId,
            'setupRevision': form.context.setupRevision,
        }
        # Filename submissions bind their filenames in setup. Prepared MRO
        # requests additionally bind registered IDs, as supplied by the approval card.
        if form.context.selectedFileIds and form.action != 'submit_camrie_simulation':
            body['fileIds'] = form.context.selectedFileIds
        async with conn.lock:
            conn.grants = {k: v for k, v in conn.grants.items() if v.expires_at > time.time()}
            if len(conn.grants) >= 20:
                raise AdapterError('too_many_pending_approvals', 429)
            data = await self._request('POST', '/api/approval/generate', token=conn.token, body=body)
            proof = self._check_approval_proof(body, data)
            ref = str(uuid4())
            conn.grants[ref] = Grant(form.action, form.sessionId, copy.deepcopy(context), proof, proof['expiresAt'])
            return {'approvalRef': ref, 'action': form.action, 'expiresAt': proof['expiresAt']}

    async def chat(self, owner, form: ChatRequest):
        conn = self._connection(owner)
        body = {
            'message': form.message,
            'sessionId': form.sessionId,
            'context': form.context.model_dump(exclude_none=True),
        }
        self._bounded(body)
        async with conn.lock:
            if form.approvalRef:
                grant = conn.grants.get(form.approvalRef)
                if (
                    grant is None
                    or grant.expires_at <= time.time()
                    or grant.session_id != form.sessionId
                    or grant.context != body['context']
                ):
                    raise AdapterError('approval_missing_expired_or_context_changed', 409)
                # Consume before dispatch. Network uncertainty never causes an automatic retry.
                del conn.grants[form.approvalRef]
                field_name = {
                    'apply_setup_correction': 'correctionApproval',
                    'resubmit_job': 'resubmissionApproval',
                }.get(grant.action, 'submissionApproval')
                body['context'][field_name] = grant.proof
            response = await self._request('POST', '/api/agent/chat', token=conn.token, body=body)
        if (
            not isinstance(response, dict)
            or not isinstance(response.get('message'), str)
            or not isinstance(response.get('actions', []), list)
            or not isinstance(response.get('toolCalls', []), list)
        ):
            raise AdapterError('invalid_agent_response', 502)
        # Preserve structured actions, validation data, citations and receipts.
        # No OpenAI conversion that would discard the workflow contract.
        return response

    async def upload(self, owner, app, file):
        conn = self._connection(owner)
        name = file.filename or ''
        suffixes = ('.dat',) if app == 'mroptimum' else ('.seq', '.mtrk', '.zip')
        if not re.fullmatch(r'[^/\\\x00-\x1f\x7f]{1,255}', name) or not name.lower().endswith(suffixes):
            raise AdapterError('unsupported_filename')
        if not file.size:
            raise AdapterError('empty_file')
        if app == 'mroptimum' and file.size > 256 * 1024 * 1024:
            raise AdapterError('input_exceeds_validation_budget', 413)

        # Brain needs the digest before it can allocate the multipart upload.
        part_size = 10 * 1024 * 1024
        digest = hashlib.md5(usedforsecurity=False)
        while block := await file.read(part_size):
            digest.update(block)
        await file.seek(0)
        if self._connection(owner) is not conn:
            raise AdapterError('brain_account_changed', 409)
        init = await self._request(
            'POST', '/api/upload_initiate', token=conn.token,
            body={'filename': name, 'filetype': 'application/octet-stream', 'filesize': file.size,
                  'filemd5': digest.hexdigest(), 'cloudapp_name': APP_NAMES[app]},
        )
        if not isinstance(init, dict) or not isinstance(init.get('response'), dict):
            raise AdapterError('invalid_upload_response', 502)
        identifier = init['response'].get('id')
        urls = init.get('partUrls')
        if (not identifier or not init.get('uploadId') or not init.get('Key')
                or not isinstance(urls, list) or len(urls) != math.ceil(file.size / part_size)):
            raise AdapterError('invalid_upload_response', 502)

        # Use a separate transport so no Brain headers or signed URLs enter client request logs.
        parts = []
        try:
            async with httpx.AsyncHTTPTransport() as storage:
                for number, url in enumerate(urls, 1):
                    target = urlsplit(url)
                    if target.scheme != 'https' or not re.fullmatch(
                        r'(?:[a-z0-9.-]+\.)?s3(?:[.-][a-z0-9-]+)*\.amazonaws\.com', target.hostname or ''
                    ):
                        raise AdapterError('invalid_upload_destination', 502)
                    request = httpx.Request('PUT', url, content=await file.read(part_size))
                    request.extensions['timeout'] = httpx.Timeout(120, connect=10).as_dict()
                    response = await storage.handle_async_request(request)
                    try:
                        if not response.is_success or not response.headers.get('etag'):
                            raise AdapterError('upload_part_failed', 502)
                        parts.append({'partNumber': number, 'etag': response.headers['etag']})
                    finally:
                        await response.aclose()
        except (ValueError, TypeError, httpx.HTTPError, httpx.InvalidURL):
            raise AdapterError('upload_part_failed', 502) from None

        result = await self._request(
            'POST', '/api/upload_finalize', token=conn.token,
            body={'uploadId': init['uploadId'], 'Key': init['Key'], 'parts': parts},
        )
        if not isinstance(result, dict) or result.get('message') != 'Upload completed successfully':
            raise AdapterError('upload_not_confirmed', 502)
        if self._connection(owner) is not conn:
            raise AdapterError('brain_account_changed', 409)
        return {'id': identifier, 'filename': name, 'size': file.size}

    async def files(self, owner, app):
        conn = self._connection(owner)
        rows = await self._request('GET', '/api/data', token=conn.token, params={'cloudapp_name': APP_NAMES[app]})
        if not isinstance(rows, list):
            raise AdapterError('invalid_catalogue_response', 502)
        return {
            'files': [
                {k: row[k] for k in ('id', 'filename', 'size', 'format', 'filetype') if k in row}
                for row in sorted(
                    (item for item in rows if isinstance(item, dict)),
                    key=lambda item: str(item.get('created_at') or ''), reverse=True,
                )
            ]
        }

    async def units(self, owner, app):
        conn = self._connection(owner)
        data = await self._request(
            'GET', '/api/computing-unit/list', token=conn.token, params={'app_name': APP_NAMES[app]}
        )
        rows = data.get('computingUnits') if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise AdapterError('invalid_computing_units_response', 502)
        # Brain's endpoint may return connection credentials. Never send those to the browser.
        return {
            'computingUnits': [
                {k: row[k] for k in ('computingUnitId', 'alias', 'appName', 'mode', 'status', 'isDefault') if k in row}
                for row in rows
                if isinstance(row, dict)
            ]
        }

    async def jobs(self, owner, job_id=None):
        conn = self._connection(owner)
        path = '/api/agent/jobs' + ('/' + str(UUID(job_id)) if job_id else '')
        return await self._request('GET', path, token=conn.token)
