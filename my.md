$ProgressPreference = 'SilentlyContinue'
Invoke-WebRequest "https://aka.ms/installazurecliwindowsx64" -OutFile "C:\central1\azcli.msi"
Start-Process msiexec.exe -Wait -ArgumentList "/I C:\central1\azcli.msi /quiet /norestart"

$env:Path += ";C:\Program Files\Microsoft SDKs\Azure\CLI2\wbin"
az version

az login

$env:PYTHONPATH="src"
python -m edd.smoke_test

