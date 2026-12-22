"""Standard-library provider boundary. Mock transport tests are not generation evidence."""
import base64
import contextlib
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib import request, error, parse

API = 'https://api.dev.runwayml.com'
VERSION = '2024-11-06'
CATALOG = Path(__file__).with_name('catalog.json')
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_PAYLOAD_BYTES = 5 * 1024 * 1024
MAX_VIDEO_BYTES = 128 * 1024 * 1024


class ProviderError(RuntimeError):
    pass


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write(path, value):
    path = Path(path)
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    with tmp.open('xb') as f:
        f.write(canonical(value))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HTTPTransport:
    """Never logs headers, payloads, exception text, or result URLs."""
    def __init__(self):
        self.opener = request.build_opener(NoRedirect())

    def json(self, method, path, token, payload=None):
        if not (path == '/v1/image_to_video' or re.fullmatch(r'/v1/tasks/[0-9a-f-]{36}', path)):
            raise ProviderError('INVALID_ENDPOINT')
        body = canonical(payload) if payload is not None else None
        if body is not None and len(body) >= MAX_PAYLOAD_BYTES:
            raise ProviderError('PAYLOAD_TOO_LARGE')
        req = request.Request(API + path, data=body,
                              method=method, headers={'Authorization': 'Bearer ' + token,
                              'X-Runway-Version': VERSION, 'Content-Type': 'application/json'})
        try:
            with self.opener.open(req, timeout=30) as response:
                raw = response.read(1024 * 1024 + 1)
                if len(raw) > 1024 * 1024:
                    raise ProviderError('RESPONSE_TOO_LARGE')
                return json.loads(raw)
        except error.HTTPError as exc:
            raise ProviderError('HTTP_' + str(exc.code)) from None
        except Exception:
            raise ProviderError('NETWORK_OR_RESPONSE_ERROR') from None

    def download(self, url, target):
        host, addresses, path = self._output_destination(url)
        # Pin the checked public IP while TLS still verifies the original CDN hostname.
        connection = http.client.HTTPSConnection(host, 443, timeout=30)
        connection._create_connection = lambda address, timeout=30, source_address=None, **kwargs: socket.create_connection(
            (addresses[0], 443), timeout, source_address)
        started = time.monotonic()
        size = 0
        sha = hashlib.sha256()
        try:
            connection.request('GET', path)
            response = connection.getresponse()
            if response.status != 200:  # Includes redirects: never followed.
                raise ProviderError('OUTPUT_HTTP_STATUS')
            with response, Path(target).open('xb') as f:
                while True:
                    if time.monotonic() - started > 120:
                        raise ProviderError('DOWNLOAD_TIMEOUT')
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_VIDEO_BYTES:
                        raise ProviderError('DOWNLOAD_TOO_LARGE')
                    sha.update(chunk)
                    f.write(chunk)
                f.flush()
                os.fsync(f.fileno())
            with Path(target).open('rb') as f:
                is_mp4 = f.read(8)[4:8] == b'ftyp'
            if size < 12 or not is_mp4:
                raise ProviderError('INVALID_MP4')
            return {'sha256': sha.hexdigest(), 'bytes': size}
        except Exception:
            raise ProviderError('DOWNLOAD_FAILED') from None
        finally:
            connection.close()

    @staticmethod
    def _output_destination(url):
        try:
            parsed = parse.urlsplit(url)
            host = (parsed.hostname or '').lower()
            if (parsed.scheme != 'https' or not host or parsed.username is not None
                    or parsed.password is not None or parsed.port not in (None, 443)
                    or parsed.fragment or any(c.isspace() for c in url)):
                raise ValueError()
            if not any(host.endswith('.' + domain) and host != domain
                       for domain in ('runwayml.com', 'runway.com', 'cloudfront.net')):
                raise ValueError()
            records = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            addresses = sorted({record[4][0] for record in records})
            if not addresses or any(not ipaddress.ip_address(ip).is_global
                                    or ipaddress.ip_address(ip).is_multicast for ip in addresses):
                raise ValueError()
            return host, addresses, parse.urlunsplit(('', '', parsed.path or '/', parsed.query, ''))
        except Exception:
            raise ProviderError('BLOCKED_OUTPUT_DESTINATION_REQUIRES_VERIFIED_PUBLIC_CDN') from None


class ProviderRegistry:
    def discover(self):
        catalog = read(CATALOG)
        catalog['providers']['RUNWAY']['credential_present'] = bool(os.environ.get('RUNWAYML_API_SECRET'))
        return catalog

    def models(self, provider):
        return self.spec(provider).get('models', {})

    def spec(self, provider):
        try:
            return self.discover()['providers'][provider.upper()]
        except KeyError:
            raise ProviderError('UNKNOWN_PROVIDER') from None


class ClipcatProvider(ProviderRegistry):
    def _blocked(self, *args, **kwargs):
        raise ProviderError('BLOCKED: CLI unavailable; binary integrity and upload timing UNKNOWN')

    quote = submit = poll = result = cost = _blocked


class RunwayProvider(ProviderRegistry):
    def __init__(self, job_dir, transport=None, clock=None):
        self.root = Path(job_dir) / 'provider_jobs'
        self.transport = transport or HTTPTransport()
        self.clock = clock or time.time
        self._outputs = {}

    @staticmethod
    def request_fingerprint(q):
        # Price/clock/path aliases never create a second authorization for identical source bytes and intent.
        return digest({'provider': q['provider'], 'job_scope': q['job_scope'], 'asset_sha256': q['asset']['sha256'],
                       **{key: q[key] for key in ('model', 'duration', 'ratio', 'resolution', 'prompt')}})

    @contextlib.contextmanager
    def _request_lock(self, fingerprint):
        folder = self.root / 'requests'
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / (fingerprint + '.lock')).open('a+b') as stream:
            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b'0')
                stream.flush()
            stream.seek(0)
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise ProviderError('REQUEST_BUSY_NO_PARALLEL_QUOTE_OR_SUBMIT') from None
            try:
                yield
            finally:
                stream.seek(0)
                if os.name == 'nt':
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream, fcntl.LOCK_UN)

    def _request_quotes(self, fingerprint):
        """Include pre-index quotes so upgrading never loses an existing submission."""
        rows = []
        for path in (self.root / 'quotes').glob('*.json'):
            q = read(path)
            if self.request_fingerprint(q) == fingerprint:
                sealed = dict(q)
                quote_id = sealed.pop('quote_sha256')
                if digest(sealed) != quote_id or path.name != quote_id + '.json':
                    raise ProviderError('LOCAL_REQUEST_INDEX_INVALID')
                rows.append(q)
        rows.sort(key=lambda row: row['created_at'])
        return rows

    def _index(self, fingerprint, rows):
        write(self.root / 'requests' / (fingerprint + '.json'),
              {'request_fingerprint': fingerprint, 'quote_history': [row['quote_sha256'] for row in rows]})

    def _assert_no_submission(self, rows):
        if any((self.root / row['quote_sha256']).exists() for row in rows):
            raise ProviderError('EXISTING_SUBMISSION_USE_POLL_OR_MANUAL_RECONCILIATION')

    def quote(self, metadata, model, duration, ratio, prompt):
        """Reads metadata only. Does not open the media, inspect credentials or call a network."""
        catalog = read(CATALOG)
        now = self.clock()
        price_date = catalog.get('public_price_verified_at') or catalog.get('researched_at')
        try:
            verified = datetime.fromisoformat(price_date.replace('Z', '+00:00'))
            if verified.tzinfo is None:
                verified = verified.replace(tzinfo=timezone.utc)
            price_timestamp = verified.timestamp()
            if not 0 <= now - price_timestamp < 86400:
                raise ValueError()
        except Exception:
            raise ProviderError('BLOCKED_PUBLIC_PRICE_STALE_OR_FUTURE') from None
        spec = catalog['providers']['RUNWAY']['models'].get(model)
        if not spec or type(duration) is not int or duration not in spec['durations'] or ratio not in spec['ratios']:
            raise ProviderError('UNSUPPORTED_SPEC')
        if not isinstance(prompt, str) or not 1 <= len(prompt) <= 1000:
            raise ProviderError('INVALID_PROMPT')
        if (not re.fullmatch('[a-f0-9]{64}', str(metadata.get('sha256', '')))
                or not metadata.get('path') or metadata.get('mime_type') not in ('image/jpeg', 'image/png', 'image/webp')
                or not isinstance(metadata.get('rights'), dict) or metadata['rights'].get('generation_allowed') is not True
                or metadata.get('person_category') not in ('no_person', 'adult_consented')):
            raise ProviderError('METADATA_RIGHTS_OR_PERSON_REQUIRED')
        # Deep-copy via canonical serialization so later caller mutation cannot alter the quote.
        q = {'provider': 'RUNWAY', 'job_scope': str(self.root.resolve()),
             'asset': json.loads(canonical(metadata)), 'model': model, 'duration': duration,
             'ratio': ratio, 'resolution': '720p', 'prompt': prompt, 'created_at': now,
             'expires_at': min(now + 86400, price_timestamp + 86400), 'price_date': price_date,
             'credits': duration * spec['credits_per_second'],
             'max_cost_usd': round(duration * spec['credits_per_second'] * .01, 2),
             'max_submissions': 1, 'auto_recharge': False, 'account_balance': 'UNKNOWN',
             'account_autobilling': 'UNKNOWN', 'account_autobilling_confirmation_required': True,
             'cost_kind': 'PUBLIC_LIST_ESTIMATE_NOT_BILLING_PROOF'}
        fingerprint = self.request_fingerprint(q)
        q['request_fingerprint'] = fingerprint
        q['quote_sha256'] = digest(q)
        with self._request_lock(fingerprint):
            rows = self._request_quotes(fingerprint)
            self._index(fingerprint, rows)
            self._assert_no_submission(rows)
            valid = [row for row in rows if now < row['expires_at']
                     and row.get('request_fingerprint') == fingerprint
                     and row.get('account_autobilling_confirmation_required') is True]
            if valid:
                return valid[-1]
            folder = self.root / 'quotes'
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / (q['quote_sha256'] + '.json')
            if not path.exists():
                write(path, q)
            self._index(fingerprint, rows + [q])
            return q

    @staticmethod
    def approval_statement(q):
        return (f"批准此job外发并生成：provider=RUNWAY；quote={q['quote_sha256']}；"
                f"upload_sha256={q['asset']['sha256']}；max_cost_usd={q['max_cost_usd']:.2f}；"
                'max_submissions=1；no_auto_recharge=true；account_autobilling_disabled=true')

    def _validate(self, q, approval, runtime):
        try:
            sealed = dict(q)
            quote_id = sealed.pop('quote_sha256')
            if not re.fullmatch('[a-f0-9]{64}', quote_id) or digest(sealed) != quote_id:
                raise ValueError()
            if read(self.root / 'quotes' / (quote_id + '.json')) != q:
                raise ValueError()
            if q['job_scope'] != str(self.root.resolve()) or self.clock() >= q['expires_at']:
                raise ValueError()
            event = approval['human_event']
            raw = Path(event['path']).read_bytes()
            if hashlib.sha256(raw).hexdigest() != event['sha256']:
                raise ValueError()
            record = json.loads(raw)
            item = record['observed_item']
            text = '\n'.join(c.get('text', '') for c in item.get('content', []) if c.get('type') == 'text')
            expected = self.approval_statement(q)
            if (runtime.get('agent_id') != '/root' or not runtime.get('thread_id')
                    or record.get('source_thread_id') != runtime['thread_id'] or item.get('type') != 'userMessage'
                    or not item.get('id') or record.get('quote_sha256') != quote_id
                    or approval.get('statement') != expected or text.strip() != expected):
                raise ValueError()
        except Exception:
            raise ProviderError('QUOTE_OR_NATIVE_HUMAN_APPROVAL_INVALID') from None
        return {'source_thread_id': record['source_thread_id'], 'message_id': item['id'],
                'event_sha256': event['sha256'], 'statement': expected}

    def submit(self, q, approval, runtime):
        proof = self._validate(q, approval, runtime)  # Before image reads or network.
        token = os.environ.get('RUNWAYML_API_SECRET')
        if not token:
            raise ProviderError('CREDENTIAL_ABSENT')
        folder = self.root / q['quote_sha256']
        receipt = {'provider': 'RUNWAY', 'quote_sha256': q['quote_sha256'], 'approval': proof,
                   'status': 'RESERVED', 'post_attempts': 0, 'actual_cost': 'UNKNOWN', 'submitted_at': self.clock()}
        with self._request_lock(self.request_fingerprint(q)):
            if folder.exists():
                raise ProviderError('QUOTE_ALREADY_RESERVED_NO_RETRY')
            self._assert_no_submission(self._request_quotes(self.request_fingerprint(q)))
            try:
                folder.mkdir()  # Atomic reservation; never removed, including failures.
            except FileExistsError:
                raise ProviderError('QUOTE_ALREADY_RESERVED_NO_RETRY') from None
            write(folder / 'receipt.json', receipt)
        try:
            with Path(q['asset']['path']).open('rb') as f:
                media = f.read(MAX_IMAGE_BYTES + 1)
            if len(media) > MAX_IMAGE_BYTES or hashlib.sha256(media).hexdigest() != q['asset']['sha256']:
                raise ProviderError('ASSET_SIZE_OR_HASH_MISMATCH')
        except Exception:
            receipt['status'] = 'BLOCKED_ASSET'
            write(folder / 'receipt.json', receipt)
            raise ProviderError('ASSET_SIZE_OR_HASH_MISMATCH') from None
        receipt.update(status='SUBMISSION_UNKNOWN', post_attempts=1)
        write(folder / 'receipt.json', receipt)  # Durable before POST; crashes remain unknown.
        payload = {'model': q['model'], 'promptText': q['prompt'], 'duration': q['duration'], 'ratio': q['ratio'],
                   'promptImage': 'data:' + q['asset']['mime_type'] + ';base64,' + base64.b64encode(media).decode('ascii')}
        if len(canonical(payload)) >= MAX_PAYLOAD_BYTES:
            receipt['status'] = 'BLOCKED_PAYLOAD_SIZE'
            receipt['post_attempts'] = 0
            write(folder / 'receipt.json', receipt)
            raise ProviderError('PAYLOAD_TOO_LARGE')
        try:
            response = self.transport.json('POST', '/v1/image_to_video', token, payload)
            task_id = self._task_id(response.get('id'))
        except Exception:
            # Even HTTP errors are not interpreted as proof of no charge; never retry.
            return receipt
        receipt.update(status='SUBMITTED', task_id=task_id)
        write(folder / 'receipt.json', receipt)
        return receipt

    @staticmethod
    def _task_id(task_id):
        try:
            parsed = uuid.UUID(task_id)
            if str(parsed) != task_id:
                raise ValueError()
            return task_id
        except Exception:
            raise ProviderError('INVALID_TASK_UUID') from None

    def _receipt(self, quote_id):
        if not re.fullmatch('[a-f0-9]{64}', str(quote_id)):
            raise ProviderError('INVALID_QUOTE_ID')
        return read(self.root / quote_id / 'receipt.json')

    def poll(self, quote_id):
        receipt = self._receipt(quote_id)
        task_id = self._task_id(receipt.get('task_id'))
        token = os.environ.get('RUNWAYML_API_SECRET')
        if not token:
            raise ProviderError('CREDENTIAL_ABSENT')
        try:
            response = self.transport.json('GET', '/v1/tasks/' + task_id, token)
        except Exception:
            receipt['poll_status'] = 'UNKNOWN'
            write(self.root / quote_id / 'receipt.json', receipt)
            return receipt
        if not isinstance(response, dict) or response.get('id') != task_id:
            receipt['poll_status'] = 'UNKNOWN'
            write(self.root / quote_id / 'receipt.json', receipt)
            return receipt
        status = response.get('status')
        if status not in ('PENDING', 'RUNNING', 'THROTTLED', 'SUCCEEDED', 'FAILED', 'CANCELED'):
            receipt['poll_status'] = 'UNKNOWN'
        else:
            receipt.update(status=status, poll_status='OK')
        if status == 'SUCCEEDED':
            outputs = response.get('output')
            if isinstance(outputs, list) and outputs and isinstance(outputs[0], str):
                self._outputs[task_id] = outputs[0]  # No signed URL persistence/logging.
            if 'generation_elapsed_seconds' not in receipt:
                receipt['generation_elapsed_seconds'] = max(0, self.clock() - receipt['submitted_at'])
                receipt['generation_elapsed_kind'] = 'CLIENT_SUBMIT_TO_FIRST_OBSERVED_SUCCESS_NOT_SERVER_COMPUTE_TIME'
        # API billing schema is unconfirmed. Do not mistake estimates or arbitrary fields for actual charges.
        receipt['actual_cost'] = 'UNKNOWN'
        write(self.root / quote_id / 'receipt.json', receipt)
        return receipt

    def result(self, quote_id):
        receipt = self._receipt(quote_id)
        folder = self.root / quote_id
        if receipt.get('result'):
            return receipt
        task_id = self._task_id(receipt.get('task_id'))
        if receipt['status'] != 'SUCCEEDED' or task_id not in self._outputs:
            raise ProviderError('POLL_SUCCESS_REQUIRED_FOR_RESULT')
        target = folder / 'original.mp4'
        partial = folder / ('download-' + uuid.uuid4().hex + '.partial')
        info = self.transport.download(self._outputs[task_id], partial)
        if target.exists():
            raise ProviderError('ORIGINAL_ALREADY_EXISTS')
        # A hard link reserves the permanent original without overwriting a concurrent download.
        os.link(partial, target)
        partial.unlink()
        receipt['result'] = dict(info, path=str(target.resolve()), kind='ORIGINAL_PROVIDER_MP4')
        write(folder / 'receipt.json', receipt)
        return receipt

    def cost(self, quote_id):
        receipt = self._receipt(quote_id)
        return {'provider': 'RUNWAY', 'quote_sha256': quote_id, 'task_id': receipt.get('task_id'),
                'actual_cost': receipt['actual_cost'], 'billing_evidence': 'UNKNOWN'}
