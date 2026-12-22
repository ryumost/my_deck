Set WshShell = CreateObject("WScript.Shell")
WshShell.CurrentDirectory = "D:\Util\my_deck"
WshShell.Run "pythonw app.py", 0, False