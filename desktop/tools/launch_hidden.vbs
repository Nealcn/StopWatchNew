' Launch a script through wscript - no console window at all.
'
' wscript.exe itself has no console. shell.Run's 2nd arg 0 = hidden
' window, 3rd arg False = do not wait (async), so the caller can exit
' immediately.
'
' Usage: wscript launch_hidden.vbs <script path> [args...]
'
' NOTE: keep this file PURE ASCII. WSH reads .vbs files using the ANSI
' code page, so non-ASCII bytes here (e.g. UTF-8 Chinese comments) get
' misparsed and the script silently does nothing.

Option Explicit

Dim shell, fso, scriptPath, cmdLine, i

Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

If WScript.Arguments.Count < 1 Then
    WScript.Quit 1
End If

scriptPath = fso.GetAbsolutePathName(WScript.Arguments(0))

cmdLine = """" & scriptPath & """"
For i = 1 To WScript.Arguments.Count - 1
    cmdLine = cmdLine & " " & WScript.Arguments(i)
Next

' 0 = hidden window, False = do not block
shell.Run cmdLine, 0, False

WScript.Quit 0
