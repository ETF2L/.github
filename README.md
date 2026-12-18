# ETF2L public org profile

`profile/README.md` is the overview everyone sees on github.com/ETF2L. It lists
the org's active public repos with their description, latest release and last
push. Private, archived and forked repos, and repos without a push for a year,
are left out. Org members see the private profile from `.github-private`
instead, and can switch to this one.

The file is generated: don't edit it by hand. The workflow
`.github/workflows/update-profile.yml` rebuilds it every night at 04:17 UTC, on
a manual run (Actions -> Update org profile -> Run workflow) and whenever
`profile.toml` or the generator changes on `main`. It commits only when the
profile actually changed. It reads only public data, with the workflow's own
token, so it needs no secret.

## Changing the profile

`profile.toml` holds the intro text, what is left out, and the sections. To
move a repo, add it to a section's `repos` list. To hide one, add it to
`hidden`. The comments at the top of `profile.toml` describe every option.

The generator is the same script as in `.github-private`: change it there and
copy it here, so both profiles keep working the same way.

## Running it locally

```sh
GH_TOKEN=$(gh auth token) python3 scripts/generate-profile.py \
    --org ETF2L --config profile.toml --output profile/README.md
```

Needs Python 3.11 or newer, nothing else.
