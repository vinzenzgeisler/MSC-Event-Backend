"""Offline AWS command-contract test: no credentials or network calls."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SNAP = 'dreiecksrennen-prod-postgres-public-final-retire-43632920320'
MOCK = r'''#!/usr/bin/python3
import json, os, sys
args=sys.argv[1:]
with open(os.environ['CALLS'], 'a') as f: f.write(' '.join(args)+'\n')
cmd=' '.join(args[:2])
def emit(v): print(json.dumps(v))
if cmd=='sts get-caller-identity': print('123'); sys.exit()
if cmd=='cloudformation list-stack-resources':
 emit({'StackResourceSummaries':[{'ResourceType':'AWS::RDS::'+t,'PhysicalResourceId':p} for t,p in [('DBSubnetGroup','subnet'),('DBParameterGroup','param'),('DBInstance','dreiecksrennen-prod-postgres-public')]]})
elif cmd=='cloudformation describe-stacks':
 emit([{'OutputKey':k,'OutputValue':v} for k,v in dict(DbSecurityGroupId='sg',DbSecretArn='secret',DbEndpoint='db.example.org',DbPort='5432',DbName='eventdb').items()])
elif cmd=='cloudformation get-template':
 emit({'Resources':{'DB':{'Type':'AWS::RDS::DBInstance','Properties':dict(DBInstanceClass='db.t3.micro',PubliclyAccessible=True,StorageEncrypted=True,BackupRetentionPeriod=30)}}})
elif cmd=='rds describe-db-snapshots':
 emit(dict(DBInstanceIdentifier='dreiecksrennen-prod-postgres-public',Status='available',Encrypted=True,Engine='postgres'))
elif cmd=='lambda get-function-configuration':
 print('true' if 'dreiecksrennen-prod-newsletter-standby-api' in args else ('true' if os.environ.get('CASE')=='legacy-active' else 'false'))
elif cmd=='events list-rules':
 if os.environ.get('CASE')=='no-schedules': emit({'Rules':[dict(Name='other-rule',State='ENABLED')]}); sys.exit()
 active=os.environ.get('CASE')=='schedule-active' and not os.path.exists(os.environ['CREATED']+'.disabled')
 emit({'Rules':[dict(Name='dreiecksrennen-prod-api-st-EmailWorkerSchedule1A2B',State='ENABLED' if active else 'DISABLED'),dict(Name='unrelated-EmailWorkerSchedule',State='ENABLED')]})
elif cmd=='events disable-rule': open(os.environ['CREATED']+'.disabled','w').close()
elif cmd=='rds describe-db-instances':
 if not os.path.exists(os.environ['CREATED']):
  print('AccessDenied' if os.environ.get('CASE')=='access-denied' else '(DBInstanceNotFound)',file=sys.stderr); sys.exit(1)
 emit(dict(Endpoint=dict(Address='wrong.example.org' if os.environ.get('CASE')=='endpoint-mismatch' else 'db.example.org'),DBInstanceClass='db.t3.micro',DeletionProtection=True,DBSubnetGroup=dict(DBSubnetGroupName='subnet'),VpcSecurityGroups=[dict(VpcSecurityGroupId='sg')],DBParameterGroups=[dict(DBParameterGroupName='param')]))
elif cmd=='rds restore-db-instance-from-db-snapshot': open(os.environ['CREATED'],'w').close()
elif cmd in ['rds wait','rds modify-db-instance']: pass
else: print('Unexpected command '+cmd,file=sys.stderr); sys.exit(2)
'''

class ReopenContract(unittest.TestCase):
    def run_case(self, case='', snapshot=SNAP):
        # Task work stays under the checkout, never /tmp.
        with tempfile.TemporaryDirectory(dir=ROOT) as folder:
            folder = Path(folder)
            (folder/'aws').write_text(MOCK)
            (folder/'aws').chmod(0o755)
            (folder/'node').write_text('#!/bin/sh\necho \'{"helpers":42,"helper_areas":4}\'\n')
            (folder/'node').chmod(0o755)
            env = dict(os.environ, PATH=str(folder)+':'+os.environ['PATH'],
                       AWS_REGION='eu-central-1', AWS_ACCOUNT_ID='123',
                       RESTORE_SNAPSHOT_ID=snapshot, PROD_NEWSLETTER_LEGACY_WRITES_ENABLED='false',
                       CASE=case, CALLS=str(folder/'calls'), CREATED=str(folder/'created'))
            result = subprocess.run(['bash', str(ROOT/'scripts/prod-standby-rds-reopen.sh')], cwd=folder, env=env, capture_output=True)
            calls = (folder/'calls').read_text() if (folder/'calls').exists() else ''
            self.assertNotIn('delete-db-instance', calls)
            self.assertNotIn('enable-rule', calls)
            self.assertNotIn('dynamodb', calls)
            return result.returncode, calls, (folder/'production-rds-reopen-manifest.json').exists()

    def test_success(self):
        code, calls, manifest = self.run_case()
        self.assertEqual(code, 0)
        self.assertTrue(manifest)
        self.assertIn('--deletion-protection', calls)

    def test_preconditions_prevent_restore(self):
        for case in ['legacy-active', 'no-schedules', 'access-denied']:
            with self.subTest(case=case):
                code, calls, manifest = self.run_case(case)
                self.assertNotEqual(code, 0)
                self.assertNotIn('restore-db-instance-from-db-snapshot', calls)
                self.assertFalse(manifest)

    def test_active_schedule_is_disabled_before_restore(self):
        code, calls, manifest = self.run_case('schedule-active')
        self.assertEqual(code, 0)
        self.assertTrue(manifest)
        self.assertLess(calls.index('events disable-rule'), calls.index('restore-db-instance-from-db-snapshot'))
        self.assertIn('dreiecksrennen-prod-api-st-EmailWorkerSchedule1A2B', calls)
        self.assertNotIn('unrelated-EmailWorkerSchedule', calls.split('disable-rule')[1].splitlines()[0])

    def test_wrong_snapshot(self):
        for snapshot in ['other', 'dreiecksrennen-prod-postgres-public-manual-1', SNAP+'-x']:
            with self.subTest(snapshot=snapshot):
                code, calls, manifest = self.run_case(snapshot=snapshot)
                self.assertNotEqual(code, 0)
                self.assertNotIn('restore-db-instance-from-db-snapshot', calls)

    def test_later_final_retire_snapshot(self):
        code, calls, manifest = self.run_case(snapshot='dreiecksrennen-prod-postgres-public-final-retire-99999999999')
        self.assertEqual(code, 0)
        self.assertTrue(manifest)

    def test_endpoint_mismatch(self):
        code, calls, manifest = self.run_case('endpoint-mismatch')
        self.assertNotEqual(code, 0)
        self.assertFalse(manifest)
        self.assertNotIn('modify-db-instance', calls)

if __name__ == '__main__': unittest.main()
