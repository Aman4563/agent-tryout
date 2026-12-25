#!/bin/sh
# Start a campaign, or go on with it:  ./scripts/campaign.sh NAME [--resume]
# It checks first that everything is there. The runner itself keeps the Mac from falling asleep.
set -eu

if [ "$#" -eq 0 ]; then
    echo "Name the campaign: ./scripts/campaign.sh NAME (as in campaigns/NAME.yaml)." >&2
    exit 2
fi
name=$1
shift
cd "$(dirname "$0")/.."

power=$(pmset -g batt)
case $power in
*"'Battery Power'"*)
    echo "The computer runs on its battery. Plug it in, then start again." >&2
    exit 1
    ;;
esac

uv run tryout doctor "$name"
exec uv run tryout run "$name" "$@"
