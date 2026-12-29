$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
Invoke-WebRequest "https://update.code.visualstudio.com/latest/win32-x64/stable" -OutFile "$env:TEMP\vscode.exe"
Start-Process -Wait "$env:TEMP\vscode.exe" -ArgumentList "/VERYSILENT /NORESTART /MERGETASKS=!runcode,addtopath"


$env:Path = [System.Environment]::GetEnvironmentVariable("Path","Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path","User")
code .
