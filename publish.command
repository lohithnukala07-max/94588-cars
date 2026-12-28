#!/bin/bash
# Double-click this file to put 94588 Cars on GitHub and turn on GitHub Pages.
# It asks you to sign in to GitHub in your browser once. No card is needed.
set -u
cd "$(dirname "$0")" || exit 1

REPO_NAME="${GITHUB_REPO:-94588-cars}"
pause() {
  if [ "${NO_PAUSE:-0}" != "1" ] && [ -t 0 ]; then
    echo ""
    read -r -p "Press Return to close..."
  fi
}

if ! command -v gh >/dev/null 2>&1; then
  echo "GitHub CLI (gh) is not installed. Install it from https://cli.github.com/ and run this file again."
  pause
  exit 1
fi

if ! gh auth status >/dev/null 2>&1; then
  echo "Opening GitHub sign-in in your browser..."
  echo "Enter the one-time code shown there, sign in, and click Authorize."
  if ! gh auth login --hostname github.com --git-protocol https --web --scopes "repo,workflow"; then
    echo "GitHub sign-in did not finish. Run this file again when you are ready."
    pause
    exit 1
  fi
fi

if ! gh auth status 2>&1 | grep -q "workflow"; then
  echo "Adding workflow permission to your GitHub login..."
  gh auth refresh --hostname github.com --scopes "workflow" >/dev/null 2>&1 || true
fi

OWNER="$(gh api user -q .login 2>/dev/null || true)"
if [ -z "$OWNER" ]; then
  echo "Could not read your GitHub username. Run 'gh auth login' in Terminal, then run this file again."
  pause
  exit 1
fi
echo "Signed in as $OWNER."

# Keep the project as a git repo on branch main.
if [ ! -d .git ]; then
  git init -b main
fi
git checkout -B main >/dev/null 2>&1 || true
if ! git config user.email >/dev/null 2>&1 || [ -z "$(git config user.email)" ]; then
  GH_EMAIL="$(gh api user -q .email 2>/dev/null || true)"
  [ -n "$GH_EMAIL" ] || GH_EMAIL="${OWNER}@users.noreply.github.com"
  git config user.email "$GH_EMAIL"
fi
if ! git config user.name >/dev/null 2>&1 || [ -z "$(git config user.name)" ]; then
  GH_NAME="$(gh api user -q .name 2>/dev/null || true)"
  [ -n "$GH_NAME" ] || GH_NAME="$OWNER"
  git config user.name "$GH_NAME"
fi
if [ -n "$(git status --porcelain)" ]; then
  git add -A
  if ! git diff --cached --quiet; then
    git commit -m "Update 94588 Cars before publishing"
  fi
fi

# Create the public repo on the first run, or push to the existing one.
if ! gh repo view "$OWNER/$REPO_NAME" >/dev/null 2>&1; then
  echo "Creating public GitHub repository $OWNER/$REPO_NAME..."
  if ! gh repo create "$REPO_NAME" --public --source=. --remote=origin --push; then
    echo "Could not create or push the repository. Check the message above."
    pause
    exit 1
  fi
else
  if ! git remote get-url origin >/dev/null 2>&1; then
    git remote add origin "https://github.com/$OWNER/$REPO_NAME.git"
  else
    git remote set-url origin "https://github.com/$OWNER/$REPO_NAME.git"
  fi
  if ! git push -u origin main; then
    echo "Could not push to $OWNER/$REPO_NAME. Check the message above."
    pause
    exit 1
  fi
fi

# Turn on Pages with GitHub Actions as the source. The workflow's GITHUB_TOKEN
# cannot do this first step, so it runs here with your own login.
if gh api "repos/$OWNER/$REPO_NAME/pages" >/dev/null 2>&1; then
  gh api --method PUT "repos/$OWNER/$REPO_NAME/pages" -f build_type=workflow >/dev/null 2>&1 || true
else
  gh api --method POST "repos/$OWNER/$REPO_NAME/pages" -f build_type=workflow >/dev/null 2>&1 || true
fi
PAGES_BUILD_TYPE="$(gh api "repos/$OWNER/$REPO_NAME/pages" --jq .build_type 2>/dev/null || true)"

# Start the first cloud refresh right away.
gh workflow run refresh.yml --repo "$OWNER/$REPO_NAME" --ref main >/dev/null 2>&1 || {
  sleep 4
  gh workflow run refresh.yml --repo "$OWNER/$REPO_NAME" --ref main >/dev/null 2>&1 || true
}

URL="https://$OWNER.github.io/$REPO_NAME/"
echo ""
echo "Site URL:    $URL"
echo "Actions:     https://github.com/$OWNER/$REPO_NAME/actions"
echo "Next runs:   every 5 hours (00:00, 05:00, 10:00, 15:00, 20:00 UTC)"
if [ "$PAGES_BUILD_TYPE" != "workflow" ]; then
  echo "Pages needs one click: open the repo, click Settings > Pages,"
  echo "and set Build and deployment > Source to GitHub Actions, then re-run the workflow."
fi

echo "Waiting for the first cloud refresh and Pages deploy (up to 3 minutes)..."
READY=0
for _attempt in $(seq 1 36); do
  HTTP_CODE="$(curl -s -o /dev/null -w '%{http_code}' -L --max-time 10 "$URL" 2>/dev/null || true)"
  if [ "$HTTP_CODE" = "200" ]; then
    READY=1
    break
  fi
  sleep 5
done
if [ "$READY" = "1" ]; then
  echo "The site is live. Opening it now."
else
  echo "The first refresh is still running. Open the Actions link above for progress;"
  echo "the site opens as soon as that first run finishes."
fi
echo ""
open "$URL" >/dev/null 2>&1 || true
pause
