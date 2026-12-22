"""ASCII staging for the installed Windows Whisper CLI; no inference engine."""
from pathlib import Path
import hashlib, os, shutil

def workspace(destination, identity):
    destination=Path(destination).resolve()
    root=os.environ.get('VIDEO_ASR_WORK_ROOT')
    if root:
        base=Path(root).resolve()
        if not str(base).isascii() or str(base).startswith(('\\\\','//')):
            raise ValueError('VIDEO_ASR_WORK_ROOT must be a preauthorized local ASCII directory')
        key=hashlib.sha256((str(destination)+'\n'+str(identity)).encode('utf-8')).hexdigest()[:24]
        folder=base/('whisper-'+key)
    elif str(destination).isascii():
        folder=destination
    else:
        raise ValueError('WHISPER_ASCII_STAGING_REQUIRED: launch with studio_local.py and its authorized task scratch')
    folder.mkdir(parents=True,exist_ok=True)
    return folder

def copy_results(prefix, destination):
    """Copy only actual SRT/JSON results; never synthesize a transcript."""
    prefix,destination=Path(prefix),Path(destination)
    destination.parent.mkdir(parents=True,exist_ok=True)
    for suffix in ['.srt','.json']:
        source=prefix.with_suffix(suffix)
        if not source.is_file() or not source.stat().st_size:
            raise ValueError('Whisper did not produce actual '+suffix)
        target=destination.with_suffix(suffix)
        if source.resolve()!=target.resolve(): shutil.copy2(source,target)
