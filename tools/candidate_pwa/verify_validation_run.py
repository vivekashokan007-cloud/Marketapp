"""Read-only GitHub proof that the exact candidate source passed the complete integration workflow."""
import json
import os
import re
import urllib.request


def validate(run, *, native_sha, run_id, repository):
    checks = (
        (str(run.get('id')) == str(run_id), 'VALIDATION_RUN_ID_MISMATCH'),
        (run.get('head_sha') == native_sha, 'VALIDATION_SOURCE_MISMATCH'),
        (run.get('status') == 'completed' and run.get('conclusion') == 'success', 'VALIDATION_NOT_SUCCESSFUL'),
        ((run.get('head_repository') or {}).get('full_name') == repository, 'VALIDATION_REPOSITORY_MISMATCH'),
        (run.get('path', '').split('@')[0] == '.github/workflows/six-batch-validation.yml', 'VALIDATION_WORKFLOW_MISMATCH'),
    )
    for ok, reason in checks:
        if not ok: raise ValueError(reason)
    return {'validation_run_id': int(run_id), 'native_sha': native_sha}


def main():
    repository = os.environ['GITHUB_REPOSITORY']
    run_id = os.environ['VALIDATION_RUN_ID']
    sha = os.environ['NATIVE_SHA']
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository) or not run_id.isdigit() or not re.fullmatch(r'[a-f0-9]{40}', sha):
        raise SystemExit('VALIDATION_INPUT_INVALID')
    request = urllib.request.Request(os.environ.get('GITHUB_API_URL', 'https://api.github.com') + '/repos/' + repository + '/actions/runs/' + run_id,
        headers={'Authorization': 'Bearer ' + os.environ['ACTIONS_READ_TOKEN'], 'Accept': 'application/vnd.github+json', 'User-Agent': 'MarketRadarCandidateValidation'})
    try:
        with urllib.request.urlopen(request, timeout=20) as response: run = json.load(response)
    except Exception:
        raise SystemExit('VALIDATION_RUN_FETCH_FAILED') from None
    print(json.dumps(validate(run, native_sha=sha, run_id=run_id, repository=repository)))


if __name__ == '__main__': main()
