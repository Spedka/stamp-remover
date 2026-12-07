# Stamp Remover

A small desktop tool that removes approval stamps from construction drawing
PDFs.

When a permit set comes back from plan review (for example from Mecklenburg
County or the City of Charlotte), every sheet carries the reviewer's approval
stamp: the county seal, the project number (e.g. `SCP-004164`) and the
approval date, sometimes with extra reviewer stamps like "REVIEWED by …" or
"Shop drawings required …". Stamp Remover gives you a clean copy of the same
drawings without those stamps, so you can reuse or reissue them, while
leaving the drawings themselves exactly as they were.

It runs entirely on your own computer: a local page opens in your browser,
and your PDFs never leave the machine.

## What it does

- **Finds the stamps for you.** Stamps are added on top of the finished
  sheet, and the app recognises them that way and pre-selects them. The same
  stamp on every sheet shows up as one entry ("Pages 1–20").
- **Shows you before it changes anything.** Each entry has a preview, and
  after removing you see the changed pages before downloading.
- **Removes reviewer comments if you want.** Comment boxes and sticky notes
  from reviewers are listed separately, unticked, so you choose which go.
- **Leaves everything else alone.** The drawing linework, title block,
  logos, engineer seals, architect's issue stamps, engineer markup
  (rectangles, clouds, lines) and sheet links are not touched. Only the
  selected items are removed, and the result is saved as a new file,
  `<name> - no stamps.pdf`. Your original is never modified.

What it can't do: remove a stamp that has been printed and scanned into the
sheet image. On scanned sets the stamp is part of the picture, so the app
won't suggest anything there.

## Run it

You need Python 3.9 or newer. Macs already have one. On Windows, install it
from [python.org](https://www.python.org/downloads/) and tick **"Add
python.exe to PATH"** on the installer's first screen. (Or skip Python and
use the [Windows EXE](#windows-exe).)

- **Windows:**
  1. Right-click the downloaded zip, choose **Properties**, tick **Unblock**
     at the bottom and click **OK**. Without this, Windows treats every file
     in it as "from the internet", and Smart App Control blocks `run.bat`.
  2. Extract the zip: right-click it, choose **Extract All…**. Running
     `run.bat` from inside the zip doesn't work.
  3. In the extracted folder, double-click `run.bat`.
  4. If a blue "Windows protected your PC" box appears, click **More info**,
     then **Run anyway**.
- **macOS:** double-click `run.command`. If macOS says it can't be opened
  because it is from an unidentified developer, right-click it, choose
  **Open**, then **Open** again. From a terminal, `bash run.command` also
  works.

The first run sets everything up (about a minute, needs internet). After that
it starts straight away. Keep the window that opens while you use the app;
close it to quit.

## Use it

1. Drop a PDF on the page (or click **Choose PDF**).
2. Check the pre-selected stamps in the previews; tick any reviewer comments
   you also want removed.
3. Click **Remove selected**, look through the "after" preview, then
   **Download cleaned PDF**.

## Windows EXE

Every push to `main` also builds a standalone `StampRemover.exe` that needs
no Python. Find it under the repository's **Actions** tab, in the latest
"Build Windows EXE" run, as the `StampRemover-Windows` artifact (kept for 30
days).

## For developers

`app.py` is a Flask app (pikepdf to edit the PDF, PyMuPDF to render
previews) served with waitress on `127.0.0.1:5000`, or the next free port.
`templates/index.html` is the whole UI. A removed stamp is pointed at an empty
form instead of being deleted, so the page never references a missing object
and the drawing content is never rewritten.
