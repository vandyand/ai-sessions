# Runs the Modal CLI with the tokens named in AISQ_MODAL_SECRETS read from the DevSecrets
# vault into this process only (jobqueue/modal_provider.py). Never prints a value.
$ErrorActionPreference = 'Stop'
. "$HOME\.config\powershell\profile.ps1" *> $null
Unlock-DevSecrets *> $null
foreach ($name in (($env:AISQ_MODAL_SECRETS ?? '') -split ',')) {
    if ($name -match '^[A-Z_][A-Z0-9_]*$') {
        Set-Item -Path "Env:$name" -Value (Get-Secret -Name $name -Vault DevSecrets -AsPlainText)
    }
}
Remove-Item Env:AISQ_MODAL_SECRETS -ErrorAction SilentlyContinue
$modal = if ($env:AISQ_MODAL_EXE) { $env:AISQ_MODAL_EXE } else { 'modal' }
& $modal @args
exit $LASTEXITCODE
