"""Offline AWS command-contract test for retire-rds: no credentials or network calls."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SNAP = 'dreiecksrennen-prod-postgres-public-manual-50000000000-1'
MOCK = r'''#!/usr/bin/python3
import json, os, sys
args=sys.argv[1:]
with open(os.environ['CALLS'], 'a') as f: f.write(' '.join(args)+'\n')
cmd=' '.join(args[:2])
case=os.environ.get('CASE')
def emit(v): print(json.dumps(v))
if cmd=='sts get-caller-identity': print('123'); sys.exit()
if cmd=='dynamodb get-item': print('2026-11-14T18:00:00Z')
elif cmd=='lambda get-function-configuration':
 if 'dreiecksrennen-prod-newsletter-standby-api' in args: print('true')
 else: print('true' if case=='legacy-active' else 'false')
elif cmd=='rds describe-db-snapshots':
 created='2026-11-01T00:00:00Z' if case=='stale-snapshot' else '2027-01-01T10:00:00Z'
 print('\t'.join(['available','dreiecksrennen-prod-postgres-public','True',created]))
elif cmd=='events list-rules':
 if case=='no-schedules': emit({'Rules':[dict(Name='other-rule',State='ENABLED')]}); sys.exit()
 disabled=os.path.exists(os.environ['STATE']+'.disabled')
 stuck=case=='disable-ignored'
 active=case in ('schedule-active','disable-ignored') and (stuck or not disabled)
 emit({'Rules':[dict(Name='dreiecksrennen-prod-api-st-EmailWorkerSchedule1A2B',State='ENABLED' if active else 'DISABLED'),
                dict(Name='dreiecksrennen-prod-api-stac-PrivacyRetentionSchedu-9Z',State='DISABLED'),
                dict(Name='unrelated-EmailWorkerSchedule',State='ENABLED')]})
elif cmd=='events disable-rule': open(os.environ['STATE']+'.disabled','w').close()
elif cmd in ['rds modify-db-instance','rds delete-db-instance','rds wait']: pass
else: print('Unexpected command '+cmd,file=sys.stderr); sys.exit(2)
'''


class RetireContract(unittest.TestCase):
    def run_case(self, case='', snapshot=SNAP):
        # Task work stays under the checkout, never /tmp.
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            folder = Path(folder)
            (folder/'aws').write_text(MOCK)
            (folder/'aws').chmod(0o755)
            env = dict(os.environ, PATH=str(folder)+':'+os.environ['PATH'],
                       AWS_REGION='eu-central-1', AWS_ACCOUNT_ID='123', GITHUB_RUN_ID='777',
                       RETIRE_SNAPSHOT_ID=snapshot, CASE=case,
                       CALLS=str(folder/'calls'), STATE=str(folder/'state'))
            result = subprocess.run(['bash', str(ROOT/'scripts/prod-standby-rds-retire.sh')],
                                    cwd=folder, env=env, capture_output=True)
            calls = (folder/'calls').read_text() if (folder/'calls').exists() else ''
            self.assertNotIn('enable-rule', calls)
            self.assertNotIn('put-item', calls)
            return result.returncode, calls, (folder/'production-standby-rds-retire-manifest.json').exists()

    def test_success_keeps_final_snapshot_and_backups(self):
        code, calls, manifest = self.run_case()
        self.assertEqual(code, 0)
        self.assertTrue(manifest)
        delete = [line for line in calls.splitlines() if line.startswith('rds delete-db-instance')][0]
        self.assertIn('--final-db-snapshot-identifier dreiecksrennen-prod-postgres-public-final-retire-777', delete)
        self.assertIn('--no-delete-automated-backups', delete)

    def test_truncated_active_schedule_is_disabled_before_delete(self):
        code, calls, manifest = self.run_case('schedule-active')
        self.assertEqual(code, 0)
        self.assertLess(calls.index('events disable-rule'), calls.index('rds delete-db-instance'))
        self.assertIn('disable-rule --name dreiecksrennen-prod-api-st-EmailWorkerSchedule1A2B', calls)
        self.assertNotIn('disable-rule --name unrelated-EmailWorkerSchedule', calls)

    def test_preconditions_prevent_delete(self):
        for case in ['legacy-active', 'stale-snapshot', 'no-schedules', 'disable-ignored']:
            with self.subTest(case=case):
                code, calls, manifest = self.run_case(case)
                self.assertNotEqual(code, 0)
                self.assertNotIn('delete-db-instance', calls)
                self.assertNotIn('modify-db-instance', calls)
                self.assertFalse(manifest)


if __name__ == '__main__':
    unittest.main()
