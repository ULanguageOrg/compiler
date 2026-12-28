"""Compatibility entry point for the recovered Python-to-U translator."""
from pathlib import Path
import runpy
_path = Path(__file__).resolve().parents[2] / 'tools' / 'py2u.py'
if __name__ == '__main__':
    runpy.run_path(str(_path), run_name='__main__')
else:
    _impl = runpy.run_path(str(_path))
    convert_file = _impl['convert_file']
    get_source_map = _impl['get_source_map']
