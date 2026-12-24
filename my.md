cd C:\
mkdir central1 -Force | Out-Null
cd central1
git clone -b edd-pipeline-clean https://github.com/srikanthot/nnm.git
cd nnm
git log --oneline -1
dir
