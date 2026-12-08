[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$workspace = Split-Path -Parent $PSScriptRoot
$taskName = 'HiringCafe AutoApply'
$directory = Join-Path $workspace 'data\runtime'
New-Item -ItemType Directory -Path $directory -Force | Out-Null
$backup = Join-Path $directory ('task-before-' + (Get-Date -Format 'yyyyMMddTHHmmss') + '.xml')
$original = Export-ScheduledTask -TaskName $taskName
Set-Content -LiteralPath $backup -Value $original -Encoding Unicode
[xml]$xml = $original
$ns = New-Object System.Xml.XmlNamespaceManager($xml.NameTable)
$ns.AddNamespace('t', $xml.DocumentElement.NamespaceURI)
$action = $xml.SelectSingleNode('//t:Actions/t:Exec', $ns)
$action.SelectSingleNode('t:Command',$ns).InnerText = [string](Join-Path $workspace '.venv\Scripts\python.exe')
$action.SelectSingleNode('t:Arguments',$ns).InnerText = '-m hiringcafe_autoapply.services.runtime'
$action.SelectSingleNode('t:WorkingDirectory',$ns).InnerText = $workspace
# Keep the original logon, repeat, retry, single-instance and user settings.
Register-ScheduledTask -TaskName $taskName -Xml $xml.OuterXml -Force | Out-Null
Enable-ScheduledTask -TaskName $taskName | Out-Null
Start-ScheduledTask -TaskName $taskName
$actual = Get-ScheduledTask -TaskName $taskName
if ($actual.Actions.Arguments -ne '-m hiringcafe_autoapply.services.runtime') {
    throw 'Runtime action did not persist.'
}
$actual | Select-Object TaskName, State
