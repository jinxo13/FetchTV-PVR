"""List open SonarQube issues, hotspots and quality gate status for a project.

Usage: python tools/sonar_issues.py <project-key>
SONAR_TOKEN and SONAR_URL (the server's https URL) come from the environment or this repository's .env. A server
whose certificate comes from a private CA is trusted by pointing SONAR_CA_FILE at that CA's root certificate.
"""
import base64
import json
import os
import ssl
import sys
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def env_file_value(name: str) -> str:
    """A value from this repository's .env (KEY=value lines; optional quotes)"""
    env = ROOT / '.env'
    if not env.is_file():
        return ''
    for line in env.read_text(encoding='utf-8').splitlines():
        key, separator, value = line.partition('=')
        if separator and key.strip() == name:
            return value.strip().strip('"').strip("'")
    return ''


def setting(name: str) -> str:
    return os.environ.get(name) or env_file_value(name)


def token() -> str:
    value = setting('SONAR_TOKEN')
    if not value:
        sys.exit('SONAR_TOKEN is not set')
    return value


def ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    ca_file = setting('SONAR_CA_FILE')
    if ca_file:
        context.load_verify_locations(cafile=str(Path(ca_file).expanduser()))
    return context


def get(path: str, **params) -> dict:
    base = setting('SONAR_URL')
    if urllib.parse.urlsplit(base).scheme != 'https':
        sys.exit('SONAR_URL must be an https URL')
    request = urllib.request.Request(f'{base}{path}?{urllib.parse.urlencode(params)}')  # noqa: S310
    auth = base64.b64encode(f'{token()}:'.encode()).decode()
    request.add_header('Authorization', f'Basic {auth}')
    with urllib.request.urlopen(request, context=ssl_context(), timeout=30) as response:  # noqa: S310
        return json.load(response)


def main(project: str) -> None:
    gate = get("/api/qualitygates/project_status", projectKey=project)["projectStatus"]
    print(f"Quality gate: {gate['status']}")
    for condition in gate.get("conditions", []):
        if condition["status"] != "OK":
            print(f"  {condition['metricKey']}: {condition.get('actualValue')} ({condition['status']})")
    issues = get("/api/issues/search", componentKeys=project, resolved="false", ps=500)
    print(f"Open issues: {issues['total']}")
    for issue in issues["issues"]:
        where = issue["component"].split(":", 1)[-1]
        print(f"  [{issue.get('severity')}/{issue['type']}] {where}:{issue.get('line', '-')} "
              f"{issue['rule']}: {issue['message']}")
    hotspots = get("/api/hotspots/search", projectKey=project, status="TO_REVIEW", ps=500)
    print(f"Security hotspots to review: {hotspots['paging']['total']}")
    for spot in hotspots["hotspots"]:
        where = spot["component"].split(":", 1)[-1]
        print(f"  [{spot['vulnerabilityProbability']}] {where}:{spot.get('line', '-')} "
              f"{spot['ruleKey']}: {spot['message']}")
    measures = get("/api/measures/component", component=project,
                   metricKeys="coverage,duplicated_lines_density,ncloc,bugs,vulnerabilities,code_smells")
    print("Measures:", {m["metric"]: m.get("value") for m in measures["component"]["measures"]})


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
