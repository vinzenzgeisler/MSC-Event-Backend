#!/usr/bin/env bash
# Restore only. Never deploy the drifted stack, mutate newsletter, or start jobs.
set -Eeuo pipefail
trap 'rc=$?; echo "::error::reopen precondition failed at line ${LINENO}: ${BASH_COMMAND}" >&2; exit $rc' ERR
region="${AWS_REGION:?}"
account="${AWS_ACCOUNT_ID:?}"
snapshot="${RESTORE_SNAPSHOT_ID:?}"
# Only final snapshots written by retire-rds are valid reopen sources.
[[ "$snapshot" =~ ^dreiecksrennen-prod-postgres-public-final-retire-[0-9]+$ ]]
[[ "${PROD_NEWSLETTER_LEGACY_WRITES_ENABLED:?}" == false ]]
[[ "$(aws sts get-caller-identity --query Account --output text)" == "$account" ]]
export AWS_DEFAULT_REGION="$region"
stack=dreiecksrennen-prod-data-stack
identifier=dreiecksrennen-prod-postgres-public
manifest=production-rds-reopen-manifest.json
verified=false
counts=null
resources="$(aws cloudformation list-stack-resources --stack-name "$stack" --output json)"
physical() {
  jq -er --arg type "$1" '[.StackResourceSummaries[] | select(.ResourceType==$type) | .PhysicalResourceId] | if length==1 then .[0] else error("Ambiguous stack resource") end' <<< "$resources"
}
outputs="$(aws cloudformation describe-stacks --stack-name "$stack" --query 'Stacks[0].Outputs' --output json)"
output() { jq -er --arg key "$1" '.[] | select(.OutputKey==$key) | .OutputValue' <<< "$outputs"; }
subnet="$(physical AWS::RDS::DBSubnetGroup)"
parameter="$(physical AWS::RDS::DBParameterGroup)"
sg="$(output DbSecurityGroupId)"
[[ "$(physical AWS::RDS::DBInstance)" == "$identifier" ]]
export DB_SECRET_ARN="$(output DbSecretArn)"
export DB_HOST="$(output DbEndpoint)" DB_PORT="$(output DbPort)" DB_NAME="$(output DbName)"
export DB_USER=eventadmin DB_SSL=true DB_SSL_REJECT_UNAUTHORIZED=true
# Match the deployed template rather than silently accepting a new CDK shape.
template="$(aws cloudformation get-template --stack-name "$stack" --query TemplateBody --output json)"
props="$(jq -ec '(if type=="string" then fromjson else . end) | [.Resources[] | select(.Type=="AWS::RDS::DBInstance") | .Properties] | if length==1 then .[0] else error("Expected one DB") end' <<< "$template")"
class="$(jq -er '.DBInstanceClass | select(type=="string")' <<< "$props")"
[[ "$class" == db.t3.micro ]]
[[ "$(jq -r '.PubliclyAccessible' <<< "$props")" == true ]]
[[ "$(jq -r '.StorageEncrypted' <<< "$props")" == true ]]
backup_days="$(jq -er '.BackupRetentionPeriod | numbers' <<< "$props")"
snap="$(aws rds describe-db-snapshots --db-snapshot-identifier "$snapshot" --query 'DBSnapshots[0]' --output json)"
jq -e --arg id "$identifier" '.DBInstanceIdentifier==$id and .Status=="available" and .Encrypted==true and .Engine=="postgres"' <<< "$snap" >/dev/null
for function in dreiecksrennen-prod-api-handler dreiecksrennen-prod-privacy-retention-worker dreiecksrennen-prod-ses-feedback-worker; do
  [[ "$(aws lambda get-function-configuration --function-name "$function" --query 'Environment.Variables.NEWSLETTER_LEGACY_WRITES_ENABLED' --output text)" == false ]]
done
[[ "$(aws lambda get-function-configuration --function-name dreiecksrennen-prod-newsletter-standby-api --query 'Environment.Variables.NEWSLETTER_WRITE_ENABLED' --output text)" == true ]]
# Any active Event schedule is a hard stop, including on retries.
# Rule names are CFN-generated and may be truncated; match on all rules, not a prefix.
event_rules() {
  aws events list-rules --output json | jq -c '[.Rules[] | select((.Name | startswith("dreiecksrennen-prod")) and (.Name | test("EmailWorkerSchedul|PrivacyRetentionSchedul|EventHubMaintenanceSchedul|RacePicUploadReconcilerSchedul"))) | {Name, State}]'
}
rules="$(event_rules)"
echo "Event schedules before reopen: $rules"
jq -e 'length>0' <<< "$rules" >/dev/null || { echo '::error::No Event schedules found' >&2; exit 1; }
# Disable before the database exists so no queued mail or retention job runs against restored data.
for rule in $(jq -r '.[] | select(.State!="DISABLED") | .Name' <<< "$rules"); do
  aws events disable-rule --name "$rule"
done
rules="$(event_rules)"
echo "Event schedules after disable: $rules"
jq -e 'length>0 and all(.[]; .State=="DISABLED")' <<< "$rules" >/dev/null
# A missing instance must be the specific service error, never an auth/network error.
errfile="$(mktemp)"
trap 'rm -f "$errfile"' EXIT
if current="$(aws rds describe-db-instances --db-instance-identifier "$identifier" --query 'DBInstances[0]' --output json 2>"$errfile")"; then
  arn="$(jq -er '.DBInstanceArn' <<< "$current")"
  tags="$(aws rds list-tags-for-resource --resource-name "$arn" --query TagList --output json)"
  jq -e --arg snap "$snapshot" 'any(.[]; .Key=="ReopenedFromSnapshot" and .Value==$snap)' <<< "$tags" >/dev/null
else
  grep -q '(DBInstanceNotFound)' "$errfile" || { echo 'Cannot establish instance absence' >&2; exit 1; }
  aws rds restore-db-instance-from-db-snapshot --db-instance-identifier "$identifier" \
    --db-snapshot-identifier "$snapshot" --db-instance-class "$class" \
    --db-subnet-group-name "$subnet" --db-parameter-group-name "$parameter" \
    --vpc-security-group-ids "$sg" --publicly-accessible --no-multi-az \
    --deletion-protection --tags "Key=ReopenedFromSnapshot,Value=$snapshot" >/dev/null
fi
aws rds wait db-instance-available --db-instance-identifier "$identifier"
current="$(aws rds describe-db-instances --db-instance-identifier "$identifier" --query 'DBInstances[0]' --output json)"
# Same name is not proof of same endpoint. Do not silently use stale CFN exports.
jq -e --arg host "$DB_HOST" --arg subnet "$subnet" --arg sg "$sg" --arg pg "$parameter" --arg class "$class" '
  .Endpoint.Address==$host and .DBInstanceClass==$class and .DeletionProtection==true
  and .DBSubnetGroup.DBSubnetGroupName==$subnet
  and ([.VpcSecurityGroups[].VpcSecurityGroupId]==[$sg])
  and any(.DBParameterGroups[]; .DBParameterGroupName==$pg)' <<< "$current" >/dev/null
aws rds modify-db-instance --db-instance-identifier "$identifier" \
  --backup-retention-period "$backup_days" --max-allocated-storage 100 --apply-immediately >/dev/null
# DB client verifies the AWS RDS CA. No credentials or row data are printed.
counts="$(node api/dist/standbyNewsletter/restoreCheck.js)"
jq -e 'all(.[]; type=="number" and .>=0)' <<< "$counts" >/dev/null
verified=true
jq -n --arg snapshot "$snapshot" --arg at "$(date -u +%FT%TZ)" --argjson counts "$counts" \
  '{snapshot:$snapshot,checkedAt:$at,sqlVerified:true,counts:$counts,schedulesEnabled:false,dataStackAdopted:false,newsletterAuthoritativeStore:"DynamoDB"}' > "$manifest"
echo 'SQL verified. Event schedules remain disabled; data stack remains frozen.'
