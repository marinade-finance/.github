#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "usage: $0 [--dry-run] <owner/repo> <reviewer: login or org/team> <package>..." >&2
  exit 2
}

dry=false
if [ "${1:-}" = --dry-run ]; then dry=true; shift; fi
[ $# -ge 3 ] || usage
repo=$1 reviewer=$2
shift 2

run() {
  if $dry; then printf '%q ' "$@"; echo; else "$@"; fi
}

if ! $dry; then
  # `npm trust` with permission flags needs npm 11.15
  printf '11.15.0\n%s\n' "$(npm --version)" | sort -CV || { echo "npm >= 11.15.0 is required" >&2; exit 1; }
fi

branch=$(gh api "repos/$repo" --jq .default_branch)
if [[ $reviewer == */* ]]; then
  type=Team
  id=$(gh api "orgs/${reviewer%/*}/teams/${reviewer#*/}" --jq .id)
else
  type=User
  id=$(gh api "users/$reviewer" --jq .id)
fi

environment=repos/$repo/environments/npm
body=$(printf '{"prevent_self_review":false,"reviewers":[{"type":"%s","id":%s}],"deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}' "$type" "$id")
if $dry; then
  echo "gh api -X PUT $environment --input - <<<'$body'"
  echo "gh api -X POST $environment/deployment-branch-policies -f name=$branch -f type=branch  # other policies get deleted"
else
  gh api -X PUT "$environment" --input - <<<"$body" >/dev/null
  policies=$environment/deployment-branch-policies
  present=false
  while read -r policy_id policy_type policy_name; do
    if [ "$policy_type $policy_name" = "branch $branch" ]; then
      present=true
    else
      gh api -X DELETE "$policies/$policy_id"
    fi
  done < <(gh api "$policies" --jq '.branch_policies[] | "\(.id) \(.type) \(.name)"')
  $present || gh api -X POST "$policies" -f "name=$branch" -f type=branch >/dev/null
fi

failed=()
for package in "$@"; do
  if ! run npm trust github "$package" --file release.yml --repo "$repo" --env npm --allow-publish --yes; then
    echo "trusted publisher not set for $package. If one exists: npm trust list $package; npm trust revoke $package --id <id>" >&2
    failed+=("$package")
    continue
  fi
  run npm access set mfa=publish "$package"
  echo "Owners of $package (each can publish by hand, review them):"
  run npm owner ls "$package"
  $dry || sleep 2
done

cat <<MSG

Manual step, the REST API cannot set it: at https://github.com/$repo/settings/environments, environment npm,
untick "Allow administrators to bypass configured protection rules".

npm expires a trusted publisher that has not published within 2 days: run this right before the first release.
MSG
if [ ${#failed[@]} -gt 0 ]; then
  echo "FAILED: ${failed[*]}" >&2
  exit 1
fi
