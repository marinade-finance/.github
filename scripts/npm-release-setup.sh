#!/usr/bin/env bash
# Run by a repository admin who can also publish the packages on npm, right before the first release of each package.
set -euo pipefail

usage() { echo "usage: $0 [--dry-run] <owner/repo> <team> <package>..." >&2; exit 2; }
die() { echo "$*" >&2; exit 1; }

dry=false
if [ "${1:-}" = --dry-run ]; then dry=true; shift; fi
for arg in "$@"; do [[ $arg != -* ]] || usage; done
[ $# -ge 3 ] || usage
repo=$1 reviewer=$2
shift 2

$dry || [[ $(npm trust github --help) == *--allow-publish* ]] || die "Need npm >= 11.15.0: run npm install -g npm@11"

# npm compares the repository name case-sensitively
info=$(gh api "repos/$repo" --jq '"\(.full_name) \(.default_branch)"') || die "Check $repo and gh auth login."
repo=${info% *} branch=${info#* }
review='any(.[].parameters; .dismiss_stale_reviews_on_push and .require_last_push_approval and'
review+=' any(.required_reviewers[]?; .minimum_approvals > 0 and .file_patterns == ["*"]))'
[[ $(gh api "repos/$repo/rules/branches/$branch" --jq "$review") == true ]] ||
  die "Cannot see that $branch of $repo needs a team's approval for all files (*) and an approval of the last push," \
    "and that a push dismisses stale approvals: set all three in the review ruleset and run again."
team=orgs/${repo%/*}/teams/$reviewer
id=$(gh api "$team" --jq .id) || die "Cannot find $team: check the team's name and that your gh login can see it."

environment=repos/$repo/environments/npm
policies=$environment/deployment-branch-policies
body='{"can_admins_bypass":false,"prevent_self_review":false,"reviewers":[{"type":"Team","id":'$id'}],'
body+='"deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}'
if $dry; then
  echo "gh api -X PUT $environment --input - <<<'$body'"
  echo "gh api -X DELETE $policies/<id>  # every policy except branch $branch"
  echo "gh api -X POST $policies -f name=$branch -f type=branch  # if missing"
else
  saved=$(gh api -X PUT "$environment" --input - <<<"$body" \
    --jq '"can_admins_bypass=\(.can_admins_bypass) reviewers=\([.protection_rules[].reviewers[]?.reviewer.id])"') ||
    die "Cannot save environment npm: check that you are an admin of $repo and run again."
  [[ $saved == *"reviewers=[$id]" ]] ||
    die "GitHub dropped reviewer $reviewer. Grant it read access and run again:" \
      "gh api -X PUT $team/repos/$repo -f permission=pull"
  [[ $saved == can_admins_bypass=false* ]] ||
    die "Admins can bypass environment npm ($saved): turn that off and run again:" \
      "https://github.com/$repo/settings/environments"
  list=$(gh api --paginate "$policies" --jq '.branch_policies[] | "\(.id) \(.type) \(.name)"') ||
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
  if $dry; then echo "$*"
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
