#!/usr/bin/env bash
# Plans one environment and prints which resources change, but no values: the log can be public.
#
#   scripts/plan.sh dev [options of terraform plan]
set -euo pipefail

environment=$1
shift
cd "$(dirname "$0")/../infra"

terraform init -input=false \
  -backend-config="environments/$environment.backend.hcl" \
  -backend-config="bucket=salesforce-fde-tfstate-$TF_VAR_aws_account_id" > /dev/null
terraform plan -input=false -var-file="environments/$environment.tfvars" -out=release.tfplan "$@" > /dev/null

plan=$(terraform show -json release.tfplan)
changes=$(jq -r '
  .resource_changes[]
  | select(.change.actions | . != ["no-op"] and . != ["read"])
  | "\(.change.actions | join(" and ")) \(.address)"' <<< "$plan" | sort)
echo "${changes:-nothing to change}"

if [ -n "${GITHUB_OUTPUT:-}" ]; then
  {
    echo "changes<<END_OF_CHANGES"
    echo "$changes"
    echo "END_OF_CHANGES"
    echo "model=$(jq -c .planned_values.outputs.model.value <<< "$plan")"
  } >> "$GITHUB_OUTPUT"
fi
