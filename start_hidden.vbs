' Runs start.bat without a window (for Windows autostart).
' To stop: Task Manager -> Details -> end python.exe and cmd.exe.
Set fso = CreateObject("Scripting.FileSystemObject")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = folder
sh.Run """" & folder & "\start.bat""", 0, False
