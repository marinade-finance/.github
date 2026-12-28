#!/usr/bin/env bash
# Run by a repository admin who can also publish the packages on npm, right before the first release of each package.
set -euo pipefail

usage() { echo "usage: $0 [--dry-run] <owner/repo> <org/team> <package>..." >&2; exit 2; }
die() { echo "$*" >&2; exit 1; }

dry=false
if [ "${1:-}" = --dry-run ]; then dry=true; shift; fi
for arg in "$@"; do [[ $arg != -* ]] || usage; done
[ $# -ge 3 ] || usage
repo=$1 reviewer=$2
shift 2
[[ $reviewer == */* ]] || die "Reviewer $reviewer is not a team: give it as org/team."

# `npm trust` with permission flags needs npm 11.15
$dry || printf '11.15.0\n%s\n' "$(npm --version)" | sort -CV || die "Need npm >= 11.15.0: run npm install -g npm@11"

# npm compares the repository name case-sensitively
info=$(gh api "repos/$repo" --jq '"\(.full_name) \(.default_branch)"') || die "Check $repo and gh auth login."
repo=${info% *} branch=${info#* }
team=orgs/${reviewer%/*}/teams/${reviewer#*/}
id=$(gh api "$team" --jq .id) || die "Cannot find team $reviewer: check its name and that your gh login can see it."

environment=repos/$repo/environments/npm
policies=$environment/deployment-branch-policies
body='{"can_admins_bypass":false,"prevent_self_review":false,"reviewers":[{"type":"Team","id":'$id'}],'
body+='"deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}'
if $dry; then
  echo "gh api -X PUT $environment --input - <<<'$body'"
  echo "gh api -X DELETE $policies/<id>  # every policy except branch $branch"
  echo "gh api -X POST $policies -f name=$branch -f type=branch  # if missing"
else
  reviewers='[.protection_rules[] | select(.type == "required_reviewers") | .reviewers[] | "\(.type):\(.reviewer.id)"]'
  saved=$(gh api -X PUT "$environment" --input - <<<"$body" \
    --jq '"can_admins_bypass=\(.can_admins_bypass) reviewers=\('"$reviewers"' | join(","))"') ||
    die "Cannot save environment npm: check that you are an admin of $repo and run again."
  if [ "$saved" != "can_admins_bypass=false reviewers=Team:$id" ]; then
    echo "GitHub saved $saved, expected can_admins_bypass=false reviewers=Team:$id." >&2
    [[ $saved == *"=Team:$id" ]] || echo "Grant read access: gh api -X PUT $team/repos/$repo -f permission=pull" >&2
    die "Fix it and run again: https://github.com/$repo/settings/environments"
  fi
  list=$(gh api --paginate "$policies?per_page=100" --jq '.branch_policies[] | "\(.id) \(.type) \(.name)"') ||
    die "Cannot list the branch policies of environment npm: run again."
  present=false
  while read -r key policy; do
    if [ "$policy" = "branch $branch" ]; then present=true
    elif [ -n "$key" ]; then gh api -X DELETE "$policies/$key" >/dev/null || die "Cannot delete $policy: run again."; fi
  done <<<"$list"
  $present || gh api -X POST "$policies" -f "name=$branch" -f type=branch >/dev/null ||
    die "Cannot allow branch $branch in environment npm: run again."
fi

failed=
# npm output is not captured: npm may ask for a 2FA code
step() {
  if $dry; then printf '%q ' "$@"; echo
  elif ! "$@"; then echo "FAILED: $*" >&2; failed+="  $*"$'\n'; fi
}
for package in "$@"; do
  step npm access set mfa=publish "$package"
  step npm trust github "$package" --file release.yml --repo "$repo" --env npm --allow-publish --yes
  echo "Revoke every publisher but $repo, release.yml, environment npm: npm trust revoke $package --id <id>"
  step npm trust list "$package"
  echo "These people can still publish $package by hand:"
  step npm access list collaborators "$package"
  $dry || sleep 2
done

echo "npm expires a publisher that has not published within 2 days: run this only for the packages of the next release."
if [ -n "$failed" ]; then
  printf 'These commands failed:\n%s' "$failed" >&2
  die 'Fix and run again. "npm trust github" fails if this publisher exists: keep it only if a release' \
    'went through it, else revoke it and run again, as npm may have expired it without showing it.'
fi
