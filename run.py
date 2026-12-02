"""Run from any folder: python /path/to/webapp/run.py."""
from pathlib import Path
import sys
import uvicorn
ROOT = Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT.parent))
sys.path.insert(0,str(ROOT.parent / 'Financiel Manager'))
if __name__ == '__main__':
    uvicorn.run('webapp.main:app', host='127.0.0.1', port=8000, reload=True, reload_dirs=[str(ROOT)])
