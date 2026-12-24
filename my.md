$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

# Python 3.12.8
Invoke-WebRequest "https://www.python.org/ftp/python/3.12.8/python-3.12.8-amd64.exe" -OutFile "$env:TEMP\py.exe"
Start-Process -Wait "$env:TEMP\py.exe" -ArgumentList "/quiet InstallAllUsers=1 PrependPath=1 Include_pip=1"

# Git for Windows
Invoke-WebRequest "https://github.com/git-for-windows/git/releases/download/v2.47.1.windows.1/Git-2.47.1-64-bit.exe" -OutFile "$env:TEMP\git.exe"
Start-Process -Wait "$env:TEMP\git.exe" -ArgumentList "/VERYSILENT /NORESTART"
