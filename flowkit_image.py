"""Pinned, single-send image tasks for FlowKit."""
import base64
import hashlib
import io
import json
import re
import threading
from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from PIL import Image

from app import (CFG, IMAGE_TASK_LOCK, MuseAuthError, MuseModelRefusalError,
                 MuseSessionUnavailable, _run_generation, store)
from engine import MuseQuotaError
from app import engine


FORMATS = {'PNG': 'image/png', 'JPEG': 'image/jpeg', 'WEBP': 'image/webp'}
MAX_BYTES = 20 * 1024 * 1024


def inspect_image(raw):
    if not 0 < len(raw) <= MAX_BYTES:
        raise ValueError('Image size')
    with Image.open(io.BytesIO(raw), formats=tuple(FORMATS)) as image:
        if image.width * image.height > 25_000_000 or getattr(image, 'n_frames', 1) != 1:
            raise ValueError('Image dimensions or frames')
        mime = FORMATS[image.format]
        width, height = image.size
        image.load()
    return dict(mime=mime, width=width, height=height, bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())


def public_task(task):
    return {k: task.get(k) for k in ('id', 'status', 'account_id', 'sent', 'result', 'error_code', 'failure_stage')}


def key_digest(key):
    if not key or len(key) > 256:
        raise HTTPException(422, 'Invalid Idempotency-Key')
    return hashlib.sha256(key.encode()).hexdigest()


def find_task(key):
    digest = key_digest(key)
    return next((t for t in store.list_tasks(len(store.tasks) + 1)
                 if t.get('flowkit_image') and t.get('image_request_key') == digest), None)


def queue_image(req, key):
    digest = key_digest(key)
    if (not req.account_id or req.n != 1 or req.aspect_ratio != '9:16'
            or req.reference_roles not in (['REF_A'], ['KOL', 'REF_A'])
            or len(req.images or []) != len(req.reference_roles)
            or not 0 < len(req.prompt.strip()) <= 8000):
        raise HTTPException(422, 'Expected pinned account, n=1, 9:16 and ordered image references')
    hashes = set()
    try:
        for ref in req.images:
            header, encoded = ref.split(',', 1)
            if len(encoded) > (MAX_BYTES + 2) // 3 * 4:
                raise ValueError('Reference size')
            data = inspect_image(base64.b64decode(encoded, validate=True))
            if header != f"data:{data['mime']};base64":
                raise ValueError('Reference MIME')
            hashes.add(data['sha256'])
    except (AttributeError, TypeError, ValueError, OSError, Image.DecompressionBombError):
        raise HTTPException(422, 'Invalid reference image bytes') from None
    fingerprint = hashlib.sha256(json.dumps(req.model_dump(), sort_keys=True).encode()).hexdigest()
    with IMAGE_TASK_LOCK:
        existing = find_task(key)
        if existing:
            if existing['image_request_hash'] != fingerprint:
                raise HTTPException(409, 'Idempotency-Key reused with different request')
            return JSONResponse(public_task(existing), status_code=202)
        account = store.get_account(req.account_id)
        if not account or not account.get('enabled') or not account.get('cookies'):
            raise HTTPException(409, 'Pinned account unavailable')
        if any(t.get('flowkit_image') and t.get('account_id') == req.account_id
               and t['status'] in ('queued', 'processing') for t in store.list_tasks(len(store.tasks) + 1)):
            raise HTTPException(409, 'Pinned account already has an image task')
        task = store.create_task('image', req.prompt, account_id=req.account_id, flowkit_image=True,
                                 image_request_key=digest, image_request_hash=fingerprint, sent=False)
        initial = public_task(task)

    def mark_sent():
        if not store.update_task(task['id'], sent=True):
            raise RuntimeError('Missing image receipt')

    def work():
        try:
            role_text = ('First image: KOL/person reference. Second image: product reference.'
                         if req.reference_roles[0] == 'KOL' else 'The attached image is the product reference.')
            result, actual = _run_generation(
                f'{req.prompt}\n\n{role_text}\nCreate one original portrait image, aspect ratio 9:16.',
                'image', req.timeout or CFG.image_timeout, account_id=req.account_id,
                reference_images=req.images, strict_account=True, on_send=mark_sent,
                on_acquired=lambda: store.update_task(task['id'], status='processing'))
            filename = result['filename']
            if (actual != req.account_id or not task['sent'] or result.get('kind') != 'image'
                    or not re.fullmatch(r'[a-f0-9]{32}\.(?:png|jpg|webp)', filename)):
                raise ValueError('Invalid result identity')
            directory = Path(CFG.media_dir).resolve()
            path = (directory / filename).resolve()
            if path.parent != directory or path.stat().st_size > MAX_BYTES:
                raise ValueError('Invalid result path or size')
            data = inspect_image(path.read_bytes())
            if data['sha256'] in hashes:
                raise ValueError('Result matches reference')
            store.update_task(task['id'], status='completed', result=dict(data, filename=filename))
        except Exception as exc:
            if isinstance(exc, MuseModelRefusalError):
                code = 'MODEL_REFUSED'
            elif isinstance(exc, MuseQuotaError):
                code = 'QUOTA'
            elif task.get('sent'):
                code = 'UNKNOWN_AFTER_SEND'
            elif isinstance(exc, (MuseAuthError, MuseSessionUnavailable)):
                code = 'AUTH'
            else:
                code = 'NOT_SENT'
            stage = getattr(engine._ensure_local(), 'image_stage', 'PREPARE_ACCOUNT')
            store.update_task(task['id'], status='failed', error_code=code, failure_stage=stage)

    threading.Thread(target=work, daemon=True).start()
    return JSONResponse(initial, status_code=202)
