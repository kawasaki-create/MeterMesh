Option Explicit
Dim shell, files, scriptPath, powershellPath, command, result
If WScript.Arguments.Count <> 1 Then WScript.Quit 2
Set shell = CreateObject("WScript.Shell")
Set files = CreateObject("Scripting.FileSystemObject")
scriptPath = files.GetAbsolutePathName(WScript.Arguments(0))
If Not files.FileExists(scriptPath) Then WScript.Quit 2
powershellPath = shell.ExpandEnvironmentStrings("%SystemRoot%") & "\System32\WindowsPowerShell\v1.0\powershell.exe"
' wscript has no console; Run's hidden window style applies from creation.
' Waiting preserves the scheduled task's Running state and exit code.
command = """" & powershellPath & """ -NoLogo -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File """ & scriptPath & """"
result = shell.Run(command, 0, True)
WScript.Quit result
