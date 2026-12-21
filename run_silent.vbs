Set WShell = CreateObject("WScript.Shell")
Set FSO = CreateObject("Scripting.FileSystemObject")
Dir = FSO.GetParentFolderName(WScript.ScriptFullName)
WShell.CurrentDirectory = Dir
WShell.Run "cmd.exe /d /c call """ & Dir & "\run_log.bat"" __hidden", 0, False
