' Open the web-quota Antigravity Lab with one double click. Zero hardcoded user paths, no console window.
Option Explicit

Dim sh, fso, root, statusFile, pyCmd, statusText, startScript, logStream
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(WScript.ScriptFullName)
statusFile = fso.BuildPath(root, "start-log.txt")
startScript = fso.BuildPath(root, "tools\start-all.py")

Function FindPythonCmd(baseRoot)
  Dim bundledPyw, bundledPy, envPath, dirs, d, cand, localApp, pyBase, folder, subFolder, bestVer, bestCand, sysRoot
  ' 1. Prefer bundled portable Python inside <root>\runtime\python
  bundledPyw = fso.BuildPath(baseRoot, "runtime\python\pythonw.exe")
  If fso.FileExists(bundledPyw) Then
    FindPythonCmd = """" & bundledPyw & """"
    Exit Function
  End If
  bundledPy = fso.BuildPath(baseRoot, "runtime\python\python.exe")
  If fso.FileExists(bundledPy) Then
    FindPythonCmd = """" & bundledPy & """"
    Exit Function
  End If

  ' 2. Search PATH without spawning a console window (skip WindowsApps Store stub)
  envPath = sh.ExpandEnvironmentStrings("%PATH%")
  dirs = Split(envPath, ";")
  For Each d In dirs
    d = Trim(d)
    If Len(d) > 0 And InStr(1, d, "WindowsApps", vbTextCompare) = 0 Then
      cand = fso.BuildPath(d, "pythonw.exe")
      If fso.FileExists(cand) Then
        FindPythonCmd = """" & cand & """"
        Exit Function
      End If
    End If
  Next
  For Each d In dirs
    d = Trim(d)
    If Len(d) > 0 And InStr(1, d, "WindowsApps", vbTextCompare) = 0 Then
      cand = fso.BuildPath(d, "python.exe")
      If fso.FileExists(cand) Then
        FindPythonCmd = """" & cand & """"
        Exit Function
      End If
    End If
  Next

  ' 3. Scan %LOCALAPPDATA%\Programs\Python\Python3*
  localApp = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%")
  pyBase = fso.BuildPath(localApp, "Programs\Python")
  If fso.FolderExists(pyBase) Then
    Set folder = fso.GetFolder(pyBase)
    bestVer = ""
    bestCand = ""
    For Each subFolder In folder.SubFolders
      If LCase(Left(subFolder.Name, 7)) = "python3" Then
        cand = fso.BuildPath(subFolder.Path, "pythonw.exe")
        If Not fso.FileExists(cand) Then
          cand = fso.BuildPath(subFolder.Path, "python.exe")
        End If
        If fso.FileExists(cand) And subFolder.Name > bestVer Then
          bestVer = subFolder.Name
          bestCand = cand
        End If
      End If
    Next
    If Len(bestCand) > 0 Then
      FindPythonCmd = """" & bestCand & """"
      Exit Function
    End If
  End If

  ' 4. Fallback to Windows Python Launcher (pyw.exe / py.exe)
  sysRoot = sh.ExpandEnvironmentStrings("%SystemRoot%")
  cand = fso.BuildPath(sysRoot, "pyw.exe")
  If fso.FileExists(cand) Then
    FindPythonCmd = """" & cand & """ -3"
    Exit Function
  End If
  cand = fso.BuildPath(sysRoot, "py.exe")
  If fso.FileExists(cand) Then
    FindPythonCmd = """" & cand & """ -3"
    Exit Function
  End If

  FindPythonCmd = ""
End Function

pyCmd = FindPythonCmd(root)
If Len(pyCmd) = 0 Then
  MsgBox "Python 3 not found. Please install Python 3 or extract portable Python into runtime\python\.", vbCritical, "Antigravity Lab"
  WScript.Quit 1
End If

sh.Run pyCmd & " """ & startScript & """", 0, True
If fso.FileExists(statusFile) Then
  On Error Resume Next
  Set logStream = fso.OpenTextFile(statusFile, 1)
  If Err.Number = 0 Then
    statusText = logStream.ReadAll
    logStream.Close
  End If
  On Error GoTo 0
  If InStr(statusText, "DOWN") > 0 Or InStr(statusText, "FAILED") > 0 Then
    MsgBox "Some parts did not start:" & vbCrLf & statusText, vbExclamation, "Antigravity Lab"
  End If
End If
