# Vista Verde HOA billing (office copy)

The billing system that runs on the office server computer. The other computers only use a web browser.

* First time: follow the printed **Network Setup Manual** (Step 1 downloads this folder to `C:\VistaVerde`,
  then double-click **SETUP.bat**).
* Every day: **START.bat** on the server computer.
* New version: close the server window, double-click **UPDATE.bat** (it backs up the records first), then **START.bat**.
* Something is not working: **CHECK.bat** lists what is fine and what is not (its report is safe to send to the developer).
* Go back to an earlier day: close the server window, double-click **RESTORE BACKUP.bat** (the present records are kept first).
* Backups and Excel copies are saved on this computer every day: the **Billing Files** shortcut on the desktop.
* Take back what SETUP changed on this computer (firewall openings, start-up task, shortcuts): **UNDO SETUP.bat**.
  The records stay.

Downloading and updating need no GitHub account. Homeowner records never leave the office computer: they are
not part of this folder's downloads and are never uploaded.
