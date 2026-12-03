# Ranobes Scraper

This Python script downloads chapters from [Ranobes in English](https://ranobes.net/) and [Ranobes in Russian](https://ranobes.com/) and saves them in an EPUB file. For English books, it requests five chapters from `ranobes.top`, then five from `ranobes.net`, and repeats. If a chapter is unavailable on one domain, including when it returns HTTP 403, the script tries the same path on the other and continues there if it works. This also applies in browser mode.

### Features

- Download a novel or a range of chapters.
- EPUB table of contents, chapter formatting, and cover when available.
- Terminal progress and HTTP error messages.

### Getting Started

Install the latest version of [Python](https://www.python.org/). It may work with older versions but has not been tested.

### Prerequisites

Install the requirements from the project folder.

```
python -m pip install -r requirements.txt
```

### Usage

Run the script from the project folder. Choose the menu language and then **Download a new book** (or **Скачать новую книгу**). Paste a novel or chapter URL. The password prompt uses hidden input. The script keeps the signed-in session in memory during the download.

```
python main.py
```
Use `--lang en` or `--lang ru` to skip the language prompt. The terminal language is independent of the site's language.

A novel URL downloads the whole book. A chapter URL starts with that chapter and continues to the end. By default, EPUBs and new progress files are saved in the project's `epub/` folder, which is created automatically and ignored by Git. A chapter URL adds the starting chapter ID to the filename.

In direct sign-in mode, `ranobes.top` and `ranobes.net` use the same credentials. The script asks for them once and signs in to each domain as needed. `ranobes.com` uses its own credentials.

On Windows, run `python main.py --save-login` to save a login in Windows Credential Manager after a successful sign-in. Both English domains use `Ranobes-Scraper:ranobes.net`. If that entry is missing, the script also checks for an older `Ranobes-Scraper:ranobes.top` entry. The Russian domain uses `Ranobes-Scraper:ranobes.com`. To update your login, run `--save-login` again. To remove it, delete the corresponding entries under Generic Credentials. Browser mode uses manual sign-in.

Direct requests advertise HTML support and Russian and English language preferences. The HTTP session manages cookies returned by each domain. In browser mode, the browser provides its own request headers and cookies.

For public novels, you can start in guest mode.

```powershell
python main.py --guest
```

You can pass the URL and output path on the command line. Supply `--start` and `--end` to download a specific range. Positions count from the linked chapter, or from the first chapter when you pass a novel URL. Both ends of the range are included.

```powershell
python main.py "https://ranobes.net/novels/123-name.html" --start 1 --end 3 -o "Novel.epub"
```

For a faster start, paste a chapter URL to skip earlier chapters. `--delay 1.5` sets the interval between requests to 1.5 seconds. The default is 3 seconds. When a server returns `Retry-After` with HTTP 403, 429, or a retryable server error, the script pauses requests to that domain for the indicated time during the current run. For delays over 60 seconds, it tries the other English domain immediately when available. If no source can provide the chapter, the download stops and keeps its progress.

When downloading to the end, the script checks that it reached the latest chapter shown on the novel page, when that information is available. If no source can provide a chapter, the script prints the error and stops. It writes the EPUB once the selected chapters are complete.

### Browser checks and resuming

Choose **Continue a book** (or **Продолжить книгу**) at startup. The menu lists files in `epub/` and in the project and current folders, so you can select older saves by number or paste their path.

- Entries marked **незавершённая загрузка** (unfinished download) show the first and last downloaded chapters. The script resumes from the saved checkpoint and includes the previously downloaded chapters. The progress file is removed once the EPUB is written successfully.
- Selecting a finished EPUB starts at the chapter after the one recorded in the book and saves a separate continuation volume. For older EPUBs without a saved chapter URL, paste the Ranobes link to the last chapter in that EPUB when prompted.

When you continue a book through the menu, the generated EPUB filename includes the first and last chapters it contains, for example `The Desolate Era - продолжение (Book 27. Chapter 7 - Book 28. Chapter 11).epub`. If a title has no chapter number, the script uses its Ranobes chapter ID. Set `-o` to use an explicit output filename.

You can also resume interrupted downloads by repeating the original command with the same starting URL, chapter range, and output path.

Choose **Build EPUB from a saved download** (or **Собрать EPUB из сохранения**) to export a `.epub.progress.sqlite3` file without a network connection or sign-in. The script writes the available chapters and their table of contents to a separate partial EPUB. You can continue downloading from the same save later.

For browser verification, install Playwright once and start in browser mode. It uses an installed copy of Microsoft Edge or Google Chrome.

```powershell
python -m pip install playwright
python main.py --browser
```

Sign in on Ranobes in the window that opens, then press Enter in PowerShell. Complete any browser verification in the same tab. The download resumes when the requested page opens. If the site leaves the tab on a separate confirmation screen, open the URL printed in PowerShell in that same tab. Keep the browser open until the EPUB is ready.

### Downloading through SSH

Pass `--ssh` to download through an SSH server you can access. The script starts a local SOCKS tunnel with OpenSSH, sends the Ranobes requests through it, and saves the EPUB and progress locally.

```powershell
python -m pip install -r requirements.txt
python main.py --ssh user@example.com --guest
```

OpenSSH uses your usual SSH keys, agent, or interactive login. You can also pass an alias from your SSH configuration or an address such as `ssh://user@example.com:2222`. The server must allow SSH TCP forwarding. Add `--browser` to send the browser session through the same tunnel. Ranobes sign-in, request delays, and `Retry-After` handling work as usual.

### Finally

Feel free to open an issue if you face any bugs or have any suggestions.
