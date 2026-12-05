set -u
branch="${BRANCH}"
title="${TITLE}"
commit_message="${COMMIT_MESSAGE:-${TITLE}}"

pr_url=""
pushed=0
created=0

# Always publish the outputs. If this run pushed the branch but then
# fails to open the pull request, remove the branch again so the next
# run starts clean.
cleanup() {
  local rc=$?
  trap - EXIT
  {
    if [[ ${created} -eq 1 ]]; then echo "created=true"; else echo "created=false"; fi
    echo "pull-request-url=${pr_url}"
  } >> "${GITHUB_OUTPUT}"
  if [[ ${rc} -ne 0 && ${pushed} -eq 1 && ${created} -eq 0 ]]; then
    echo "::warning::Removing branch ${branch} because the pull request could not be created"
    gh api -X DELETE "repos/${GH_REPO}/git/refs/heads/${branch}" --silent || true
  fi
  exit "${rc}"
}
trap cleanup EXIT

if [[ ! "${branch}" =~ ^[A-Za-z0-9][A-Za-z0-9._/+-]*$ ]] || ! git check-ref-format "refs/heads/${branch}"; then
  echo "::error::'branch' is not a valid branch name"
  exit 1
fi
if [[ ! "${COMMIT_USER_NAME}" =~ ^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\[bot\])?$ ]]; then
  echo "::error::'commit-user-name' is not a valid GitHub login"
  exit 1
fi

# Login of the account that authors the pull request: the owner of the
# token if it can be determined (personal access tokens), otherwise the
# configured commit user (GITHUB_TOKEN, GitHub App tokens).
me="$(gh api user --jq '.login' 2>/dev/null || true)"
[[ -n "${me}" ]] || me="${COMMIT_USER_NAME}"

# Idempotent (a schedule may run every day): a pull request for this exact
# branch means there is nothing to do if it is
#  - open or merged, or
#  - opened by this account and closed by somebody else (declined).
# It does not count if it was opened by a different account, or if this
# account closed it itself (a replacement, e.g. by a forced run), so a
# new one is opened then.
# Assigned separately so that an API failure stops the run.
existing="$(gh api -X GET "repos/${GH_REPO}/pulls" \
              -f state=all -f per_page=100 -f head="${GH_REPO%%/*}:${branch}" \
              --jq '.[] | [.number, .state, (if .merged_at then "merged" else "unmerged" end), .user.login] | @tsv')"
# (No empty field in the output: read would merge adjacent tabs.)
while IFS=$'\t' read -r pr_number pr_state pr_merged pr_author; do
  [[ -n "${pr_state}" ]] || continue
  blocks=0
  # GitHub logins are case-insensitive.
  if [[ "${pr_state}" == "open" || "${pr_merged}" == "merged" ]]; then
    blocks=1
  elif [[ "${pr_author,,}" == "${me,,}" ]]; then
    # Closed without merging and opened by this account: it only blocks
    # if somebody else closed it. An unknown closer counts as somebody else.
    closed_by="$(gh api "repos/${GH_REPO}/issues/${pr_number}" --jq '.closed_by.login // ""')"
    [[ "${closed_by,,}" == "${me,,}" ]] || blocks=1
  fi
  if [[ ${blocks} -eq 1 ]]; then
    echo "Pull request #${pr_number} for ${branch} already exists (${pr_state}, ${pr_merged}, opened by ${pr_author}), nothing to do"
    exit 0
  fi
done <<< "${existing}"

# Reaching this point means there is no pull request for the branch that
# blocks a new one. If the branch itself exists it is a leftover of an
# earlier run or the branch of a pull request declined by another account,
# and may be based on an old commit, so it is rebuilt from the current
# checkout and replaced. Any error other than "not found" stops the run
# instead of silently looking like "no branch".
ref_file="$(mktemp)"
if gh api "repos/${GH_REPO}/git/ref/heads/${branch}" > "${ref_file}" 2> "${ref_file}.err"; then
  old_sha="$(jq -r '.object.sha' "${ref_file}")"
elif grep -q 'HTTP 404' "${ref_file}.err"; then
  old_sha=""
else
  cat "${ref_file}.err" >&2
  exit 1
fi

# Only files that already exist are modified, so no untracked file can slip in.
git add --update -- .
if git diff --cached --quiet; then
  echo "::warning::The working tree has no changes to tracked files, no pull request needed"
  exit 0
fi

# The commit is created with the GitHub API instead of git, so that
# GitHub signs it: commits made through the API with GITHUB_TOKEN or a
# GitHub App token show as "Verified". (With a personal access token
# the commit is created the same way, but GitHub does not sign it.)
# The commit sits on top of the checked out commit, which must exist on
# GitHub, and contains the staged changes: a blob per modified file and
# a deletion per removed file.
base_sha="$(git rev-parse HEAD)"
base_tree="$(gh api "repos/${GH_REPO}/git/commits/${base_sha}" --jq '.tree.sha')"
work="$(mktemp -d)"
entries="${work}/entries.jsonl"
: > "${entries}"
while IFS= read -r -d '' status && IFS= read -r -d '' path; do
  if [[ "${status}" == "D" ]]; then
    jq -cn --arg path "${path}" '{path: $path, mode: "100644", type: "blob", sha: null}' >> "${entries}"
    continue
  fi
  # Mode and blob of the staged version (stage 0), e.g. "100644 <sha> 0<TAB>path".
  read -r mode blob _ < <(git ls-files --stage -- ":(literal)${path}")
  if [[ "${mode}" == "160000" ]]; then
    echo "::error::Changing a submodule is not supported (${path})"
    exit 1
  fi
  git cat-file blob "${blob}" | base64 | tr -d '\n' > "${work}/content"
  jq -n --rawfile content "${work}/content" '{content: $content, encoding: "base64"}' > "${work}/blob.json"
  new_blob="$(gh api "repos/${GH_REPO}/git/blobs" --input "${work}/blob.json" --jq '.sha')"
  if [[ "${new_blob}" != "${blob}" ]]; then
    echo "::error::GitHub stored ${path} with a different hash than git"
    exit 1
  fi
  jq -cn --arg path "${path}" --arg mode "${mode}" --arg sha "${blob}" \
    '{path: $path, mode: $mode, type: "blob", sha: $sha}' >> "${entries}"
done < <(git diff --cached --name-status --no-renames -z HEAD)

jq -s --arg base "${base_tree}" '{base_tree: $base, tree: .}' "${entries}" > "${work}/tree.json"
tree="$(gh api "repos/${GH_REPO}/git/trees" --input "${work}/tree.json" --jq '.sha')"

# No author or committer: GitHub then uses the account of the token and signs the commit.
jq -n --arg message "${commit_message}" --arg tree "${tree}" --arg parent "${base_sha}" \
  '{message: $message, tree: $tree, parents: [$parent]}' > "${work}/commit.json"
commit_sha="$(gh api "repos/${GH_REPO}/git/commits" --input "${work}/commit.json" --jq '.sha')"
verified="$(gh api "repos/${GH_REPO}/git/commits/${commit_sha}" --jq '.verification.verified')"
echo "Created commit ${commit_sha} (signature verified: ${verified})"

if [[ -n "${old_sha}" ]]; then
  echo "Branch ${branch} exists without a pull request (leftover of an earlier run), replacing it"
  # The API has no compare-and-swap: check that the branch has not moved
  # since it was looked up above, so a push from somebody else in the
  # meantime is not clobbered.
  current_sha="$(gh api "repos/${GH_REPO}/git/ref/heads/${branch}" --jq '.object.sha')"
  if [[ "${current_sha}" != "${old_sha}" ]]; then
    echo "::error::Branch ${branch} changed while this run was working, not replacing it"
    exit 1
  fi
  gh api -X PATCH "repos/${GH_REPO}/git/refs/heads/${branch}" \
    -f sha="${commit_sha}" -F force=true --silent
else
  # Fails if the branch was created in the meantime.
  gh api "repos/${GH_REPO}/git/refs" \
    -f ref="refs/heads/${branch}" -f sha="${commit_sha}" --silent
fi
pushed=1

pr_url="$(gh pr create --head "${branch}" --base "${BASE_BRANCH}" \
            --title="${title}" --body="${BODY}")"
created=1
echo "Created ${pr_url}"

# A missing label must not undo a successfully created pull request.
IFS=',' read -r -a label_list <<< "${LABELS}"
for label in "${label_list[@]}"; do
  label="${label#"${label%%[![:space:]]*}"}"
  label="${label%"${label##*[![:space:]]}"}"
  [[ -n "${label}" ]] || continue
  gh pr edit "${pr_url}" --add-label="${label}" || echo "::warning::Could not add the '${label}' label"
done

