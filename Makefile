.PHONY: install test init fetch score run daemon dashboard followups

install:        ## create the env and download the Chromium build Playwright drives
	uv sync
	uv run playwright install chromium

test:
	uv run pytest

init:           ## database, sponsor registers, ATS token discovery
	uv run sponsorjobs init

fetch:
	uv run sponsorjobs fetch

score:
	uv run sponsorjobs score

run:            ## fetch + score once (what cron calls)
	uv run sponsorjobs run

daemon:         ## stay running and do `run` every day at 08:00 IST
	uv run sponsorjobs run --daemon

dashboard:
	uv run sponsorjobs dashboard

followups:
	uv run sponsorjobs followups
