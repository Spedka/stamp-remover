# Stamp Remover

Removes county approval stamps (and, if you choose, reviewer comments) from
construction drawing PDFs. It runs on your own computer: a small local web
page opens in your browser, and your PDFs never leave the machine.

## Run it

You need Python 3.9 to 3.13 ([python.org](https://www.python.org/downloads/);
on Windows, tick "Add python.exe to PATH" during install).

- **Windows:** double-click `run.bat`.
- **macOS:** double-click `run.command`. If macOS says it can't be opened
  because it is from an unidentified developer, right-click it, choose
  **Open**, then **Open** again. From a terminal, `bash run.command` also
  works.

The first run sets everything up (takes a minute, needs internet). After that
it starts straight away. Keep the window that opens while you use the app;
close it to quit.

## Use it

1. Drop a PDF on the page.
2. Likely stamps are found and pre-selected. One checkbox covers every page
   a stamp appears on. Check the previews; tick any reviewer comments you also
   want gone.
3. Click **Remove selected**, check the "after" preview, then download
   `<name> - no stamps.pdf`.

Engineer markup (rectangles, clouds, lines), sheet links and the drawing
content itself are never touched.

## Windows EXE

Every push to `main` builds a standalone `StampRemover.exe` (no Python
needed) under the repository's **Actions** tab, as the `StampRemover-Windows`
artifact.
