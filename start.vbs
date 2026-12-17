Option Explicit
Dim shell, fs, project, python, entry, command
Set shell = CreateObject("WScript.Shell")
Set fs = CreateObject("Scripting.FileSystemObject")
project = fs.GetParentFolderName(WScript.ScriptFullName)
python = fs.BuildPath(project, ".venv\Scripts\pythonw.exe")
entry = fs.BuildPath(project, "run.py")
If Not fs.FileExists(python) Then
    MsgBox "Virtual environment not found. Run install.bat first.", vbExclamation, "Douyin Fire"
    WScript.Quit 1
End If
shell.CurrentDirectory = project
command = Chr(34) & python & Chr(34) & " " & Chr(34) & entry & Chr(34) & " --wait --send"
shell.Run command, 0, False