#!/usr/bin/env python3
"""u2c-diag — JSON diagnostics for U source files.

Usage:
    python3 -m u2c.diag [--json] [--sarif] file.u [file2.u ...]

Outputs diagnostics in JSON or SARIF format for editor/IDE integration.

JSON output format (one object per invocation):
{
  "file": "path/to/file.u",
  "diagnostics": [
    {
      "severity": "error" | "warning",
      "message": "...",
      "line": 4,
      "column": 1,
      "source": "u2c"
    }
  ],
  "summary": { "errors": 2, "warnings": 1 }
}

SARIF output follows the Static Analysis Results Interchange Format v2.1.0,
compatible with GitHub Code Scanning, VS Code SARIF Viewer, etc.
"""

import json
import re
import sys
import os

def parse_diag_line(text: str) -> dict:
    """Parse 'Line N: message' or 'Line N, col C: message' into structured form."""
    m = re.match(r'Line\s+(\d+)(?:,\s*col\s+(\d+))?:\s*(.*)', text)
    if m:
        return {
            'line': int(m.group(1)),
            'column': int(m.group(2)) if m.group(2) else 1,
            'message': m.group(3)
        }
    return {'line': 1, 'column': 1, 'message': text}


def lint_file(filepath: str) -> dict:
    """Lint a single file and return structured diagnostics."""
    from u2c.linter import lint
    try:
        source = open(filepath, 'r').read()
    except (OSError, IOError) as e:
        return {
            'file': filepath,
            'diagnostics': [{
                'severity': 'error',
                'message': f'Cannot read file: {e}',
                'line': 1, 'column': 1, 'source': 'u2c'
            }],
            'summary': {'errors': 1, 'warnings': 0}
        }

    errors, warnings, _, _ = lint(source, filepath)
    diagnostics = []
    for e in errors:
        d = parse_diag_line(e)
        d['severity'] = 'error'
        d['source'] = 'u2c'
        diagnostics.append(d)
    for w in warnings:
        d = parse_diag_line(w)
        d['severity'] = 'warning'
        d['source'] = 'u2c'
        diagnostics.append(d)

    return {
        'file': filepath,
        'diagnostics': diagnostics,
        'summary': {'errors': len(errors), 'warnings': len(warnings)}
    }


def to_sarif(results: list) -> dict:
    """Convert lint results to SARIF v2.1.0 format."""
    sarif_results = []
    for r in results:
        for d in r['diagnostics']:
            sarif_results.append({
                'ruleId': 'u2c/' + d['severity'],
                'level': 'error' if d['severity'] == 'error' else 'warning',
                'message': {'text': d['message']},
                'locations': [{
                    'physicalLocation': {
                        'artifactLocation': {
                            'uri': r['file'],
                            'uriBaseId': '%SRCROOT%'
                        },
                        'region': {
                            'startLine': d['line'],
                            'startColumn': d['column']
                        }
                    }
                }]
            })

    return {
        '$schema': 'https://raw.githubusercontent.com/oasis-tcs/sarif-spec/main/sarif-2.1/schema/sarif-schema-2.1.0.json',
        'version': '2.1.0',
        'runs': [{
            'tool': {
                'driver': {
                    'name': 'u2c',
                    'version': '0.1.0',
                    'informationUri': 'https://u-language.dev',
                    'rules': [
                        {
                            'id': 'u2c/error',
                            'shortDescription': {'text': 'U language error'},
                            'defaultConfiguration': {'level': 'error'}
                        },
                        {
                            'id': 'u2c/warning',
                            'shortDescription': {'text': 'U language warning'},
                            'defaultConfiguration': {'level': 'warning'}
                        }
                    ]
                }
            },
            'results': sarif_results
        }]
    }


def main():
    args = sys.argv[1:]
    fmt = 'json'
    files = []
    for a in args:
        if a == '--json':
            fmt = 'json'
        elif a == '--sarif':
            fmt = 'sarif'
        elif a.startswith('-'):
            print(f'Unknown flag: {a}', file=sys.stderr)
            sys.exit(1)
        else:
            files.append(a)

    if not files:
        print('Usage: python3 -m u2c.diag [--json|--sarif] file.u [...]',
              file=sys.stderr)
        sys.exit(1)

    results = [lint_file(f) for f in files]
    total_errors = sum(r['summary']['errors'] for r in results)

    if fmt == 'sarif':
        print(json.dumps(to_sarif(results), indent=2))
    else:
        if len(results) == 1:
            print(json.dumps(results[0], indent=2))
        else:
            print(json.dumps(results, indent=2))

    sys.exit(1 if total_errors > 0 else 0)


if __name__ == '__main__':
    main()
