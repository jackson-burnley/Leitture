# Gera de novo o "Leitture.exe" depois de mudar o código.
# Uso: clique com o botão direito > Executar com o PowerShell (ou rode na pasta programa).
Set-Location $PSScriptRoot
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm "build_exe\Leitture.spec" --distpath build_exe\dist --workpath build_exe\work
if ($?) {
    Copy-Item "build_exe\dist\Leitture.exe" ".\Leitture.exe" -Force
    Remove-Item -Recurse -Force build_exe\work, build_exe\dist
    Write-Host "Pronto: Leitture.exe atualizado."
}
