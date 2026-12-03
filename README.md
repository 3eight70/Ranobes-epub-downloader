# Ranobes Scraper

This Python script downloads chapters from [Ranobes in English](https://ranobes.net/) and [Ranobes in Russian](https://ranobes.com/) and saves them in an EPUB file. Older `ranobes.top` links are opened on `ranobes.net`.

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

On Windows, run `python main.py --save-login` and enter your credentials at the prompts. After a successful sign-in, the script saves them in Windows Credential Manager. Subsequent runs with `python main.py` reuse the saved credentials for the selected site. Use `--save-login` again to update them. To remove a saved login, delete its entry (`Ranobes-Scraper:ranobes.net` or `Ranobes-Scraper:ranobes.com`) under Generic Credentials in Windows Credential Manager. Browser mode uses manual sign-in.

For public novels, you can start in guest mode.

```powershell
python main.py --guest
```

You can pass the URL and output path on the command line. Supply `--start` and `--end` to download a specific range. Positions count from the linked chapter, or from the first chapter when you pass a novel URL. Both ends of the range are included.

```powershell
python main.py "https://ranobes.net/novels/123-name.html" --start 1 --end 3 -o "Novel.epub"
```

For a faster start, paste a chapter URL to skip earlier chapters. `--delay 1.5` sets the interval between requests to 1.5 seconds. The default is 3 seconds. On `HTTP 429`, the script follows the server's `Retry-After` header when present.

When downloading to the end, the script checks that it reached the latest chapter shown on the novel page, when that information is available. If a chapter fails, the script prints the URL and stops. It writes the EPUB once the selected chapters are complete.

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


### Lithium: EPUB Reader

Personally, I prefer the [Lithium: EPUB Reader](https://play.google.com/store/apps/details?id=com.faultexception.reader) due to its simplicity and ease of use to read .epub files.

<table>
    <tr>
        <td><img src = "images/Lithium/lithium_1.png" height = 400 width = 180 alt = "lithium_1"></td>
        <td><img src = "images/Lithium/lithium_2.png" height = 400 width = 180 alt = "lithium_2"></td>
        <td><img src = "images/Lithium/lithium_3.png" height = 400 width = 180 alt = "lithium_3"></td>
        <td><img src = "images/Lithium/lithium_4.png" height = 400 width = 180 alt = "lithium_4"></td>
    </tr>
</table>

### Finally

Feel free to open an issue if you face any bugs or have any suggestions.
