"""Current-user login shortcut. Never changes other startup entries."""
import base64
import json
import os
from pathlib import Path
import subprocess

from .core import Rejected

NAME='FerrofluidDailyVoice.lnk'


def startup_folder():
    return Path(os.environ['APPDATA'])/'Microsoft/Windows/Start Menu/Programs/Startup'


def shortcut(path,target,arguments,*,remove=False,replace_from=None):
    path,target=Path(path).absolute(),Path(target).absolute()
    if not target.is_file():raise Rejected('DAILY_SHORTCUT_TARGET_MISSING')
    def literal(value):return "'"+str(value).replace("'","''")+"'"
    script=f"""$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false)
$shell=New-Object -ComObject WScript.Shell
$path={literal(path)}
$target={literal(target)}
$arguments={literal(arguments)}
$replaceTarget={literal(replace_from[0] if replace_from else '')}
$replaceArguments={literal(replace_from[1] if replace_from else '')}
if (Test-Path -LiteralPath $path) {{
  $old=$shell.CreateShortcut($path)
  if ($old.TargetPath -ne $target -or $old.Arguments -ne $arguments) {{
    if (-not $replaceTarget -or $old.TargetPath -ne $replaceTarget -or $old.Arguments -ne $replaceArguments) {{
      throw 'DAILY_SHORTCUT_OWNERSHIP_MISMATCH'
    }}
  }}
}}
if ({'$true' if remove else '$false'}) {{
  if (Test-Path -LiteralPath $path) {{ Remove-Item -LiteralPath $path }}
}} else {{
  $link=$shell.CreateShortcut($path)
  $link.TargetPath=$target
  $link.Arguments=$arguments
  $link.WorkingDirectory={literal(target.parent)}
  $link.WindowStyle=7
  $link.Description='磁流体音响日常语音'
  $link.Save()
}}
@{{path=$path;installed=(Test-Path -LiteralPath $path)}} | ConvertTo-Json -Compress
"""
    result=subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-EncodedCommand',
        base64.b64encode(script.encode('utf-16le')).decode()],capture_output=True,
        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),timeout=20)
    if result.returncode:
        code='DAILY_SHORTCUT_OWNERSHIP_MISMATCH' if b'DAILY_SHORTCUT_OWNERSHIP_MISMATCH' in result.stderr else 'DAILY_SHORTCUT_FAILED'
        raise Rejected(code)
    return json.loads(result.stdout.decode('utf-8-sig',errors='replace'))
