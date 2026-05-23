Set WshShell = CreateObject("WScript.Shell")
WshShell.CurrentDirectory = "C:\Users\15112\Desktop\scanner\ReliabilityScanner_5060"
WshShell.Run "C:\Users\15112\AppData\Local\Programs\Python\Python312\python.exe -u app.py", 0, False
