' Starts the bot with no visible window. The \AlgoTrade scheduled task runs this
' (see scripts/algo_trade_task.xml).
'
' The last argument to Run must stay True. It makes this script wait for the bot,
' so the task stays "running" (IgnoreNew then skips the 30-minute repeats instead
' of starting a second bot), and it returns the bot's exit code, which
' RestartOnFailure needs. "conhost --headless" always returns 0.
'
' Output still goes to a file, never a console: see main.build_log_handlers.
Option Explicit
Dim fso, shell
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
shell.CurrentDirectory = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
WScript.Quit shell.Run("cmd.exe /c .venv\Scripts\python.exe main.py >> logs\stdout.log 2>&1", 0, True)
