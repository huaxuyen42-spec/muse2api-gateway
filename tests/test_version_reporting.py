"""Offline scheduling, budget, persistence and provenance regressions."""
import json
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory(prefix='muse-scheduler-test-')
os.environ.update(MUSE2API_HOME=HOME.name, MUSE2API_PROFILE_ROOT=HOME.name,
                  MUSE2API_KEY='scheduler-test', MUSE2API_AUTO_UPDATE='0')
import app


class VersionReportingTests(unittest.TestCase):
    def test_version_check_never_upgrades_or_masks_version(self):
        app._UPDATE_CACHE['ts']=0
        def get(url,**kwargs):
            body={'version':'1.6.10'} if 'raw.githubusercontent' in url else [{'sha':'abcdef01234','commit':{'message':'fix','committer':{'date':'2026-11-13'}}}]
            return SimpleNamespace(raise_for_status=lambda:None,json=lambda:body)
        with patch.object(app,'_read_local_version',return_value={'version':'1.6.9'}),patch.dict(os.environ,{'MUSE2API_BUILD_SHA':'1234567890'}),patch('requests.get',side_effect=get),patch.object(app,'_upgrade_from_github_sync') as upgrade:
            result=app._check_update_sync(force=True)
        self.assertEqual(result['local_version'],'1.6.9');self.assertEqual(result['remote_version'],'1.6.10')
        self.assertEqual(result['local_sha'],'1234567');self.assertTrue(result['has_update']);self.assertFalse(result['up_to_date'])
        upgrade.assert_not_called()
        with patch('requests.get',side_effect=ConnectionError('offline')):
            result=app._check_update_sync(force=True)
        self.assertIsNone(result['up_to_date']);self.assertTrue(result['check_error'])

    def test_default_repo_and_managed_mode_protect_flowkit_fork(self):
        self.assertEqual(app.REPO_SLUG, 'huaxuyen42-spec/muse2api-gateway')
        self.assertEqual(app.REPO_URL, 'https://github.com/huaxuyen42-spec/muse2api-gateway')
        self.assertTrue(app.MANAGED_DEPLOYMENT)
        html = (ROOT / 'admin.html').read_text(encoding='utf-8')
        self.assertIn('huaxuyen42-spec/muse2api-gateway', html)
        self.assertIn('git pull --ff-only', html)

    def test_managed_upgrade_pull_and_push_are_blocked_at_backend(self):
        with patch.object(app, 'MANAGED_DEPLOYMENT', True), patch('requests.get') as get, patch.object(app, '_git') as git_cmd:
            with self.assertRaises(app.HTTPException) as cm:
                app._upgrade_from_github_sync()
            self.assertEqual(cm.exception.status_code, 409)
            self.assertIn('git pull --ff-only', str(cm.exception.detail))
            with self.assertRaises(app.HTTPException) as cm_upg:
                asyncio.run(app.admin_upgrade_now({}, None))
            self.assertEqual(cm_upg.exception.status_code, 409)
            with self.assertRaises(app.HTTPException) as cm_push:
                asyncio.run(app.admin_repo_push({'message': 'x', 'github_token': 'tok'}, None))
            self.assertEqual(cm_push.exception.status_code, 409)
            get.assert_not_called()
            git_cmd.assert_not_called()

    def test_git_checkout_never_mutates_origin_or_force_overwrites_diverged_fork(self):
        # _ensure_git_repo must never call remote set-url when .git already exists.
        with patch('os.path.exists', return_value=True), patch.object(app, '_git') as git_cmd:
            app._ensure_git_repo('tok')
            git_cmd.assert_not_called()

        # Even if MANAGED_DEPLOYMENT is False on a git checkout, diverged branches must fail closed (409)
        # using --ff-only, never checkout -f, reset --mixed, or tarball fallback!
        target = 'a' * 40
        calls = []
        def fake_git(args, timeout=30):
            calls.append(list(args))
            if args[0] == 'status':
                return SimpleNamespace(returncode=0, stdout='', stderr='')
            if args[0] == 'fetch':
                return SimpleNamespace(returncode=0, stdout='', stderr='')
            return SimpleNamespace(returncode=1, stdout='', stderr='Not possible to fast-forward')
        app.store.tasks = {}
        with patch.object(app, 'MANAGED_DEPLOYMENT', False), \
             patch.object(app, '_check_update_sync', return_value={'remote_commit': target}), \
             patch('os.path.exists', return_value=True), \
             patch.object(app, '_git', side_effect=fake_git), \
             patch('requests.get') as get:
            with self.assertRaises(app.HTTPException) as cm:
                app._upgrade_from_github_sync()
            self.assertEqual(cm.exception.status_code, 409)
            get.assert_not_called()
        flat = [' '.join(c) for c in calls]
        self.assertTrue(any('merge --ff-only' in c for c in flat), flat)
        self.assertFalse(any('checkout -f' in c or 'reset --mixed' in c or 'remote set-url' in c for c in flat), flat)

    def test_failed_upgrade_does_not_record_remote_as_installed(self):
        target = 'a' * 40
        marker = Path(HOME.name) / 'failed-installed-sha'
        app.store.tasks = {}
        with patch.object(app, 'MANAGED_DEPLOYMENT', False), \
             patch.object(app, '_check_update_sync', return_value={'remote_commit': target}), \
             patch('os.path.exists', return_value=False), \
             patch.object(app, '_installed_sha_file', return_value=str(marker)), \
             patch('requests.get', return_value=SimpleNamespace(status_code=503)):
            with self.assertRaises(app.HTTPException) as cm:
                app._upgrade_from_github_sync()
        self.assertEqual(cm.exception.status_code, 502)
        self.assertFalse(marker.exists())


if __name__=="__main__":unittest.main(verbosity=2)
