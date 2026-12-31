// Keep the launcher independent of the runtime so setup can update a running CLI.
#include <windows.h>
#include <stdio.h>
#include <wchar.h>

// Keep waiting on Ctrl-C while Python, which receives it too, restores files.
static BOOL WINAPI keep_waiting(DWORD event) {
    return event == CTRL_C_EVENT || event == CTRL_BREAK_EVENT;
}

int wmain(void) {
    static wchar_t root[32768], path[32768], command[32768];
    wchar_t version[32] = {0};
    DWORD length = GetModuleFileNameW(NULL, root, _countof(root));
    if (!length || length >= _countof(root)) return 1;
    *wcsrchr(root, L'\\') = 0;
    if (swprintf(path, _countof(path), L"%ls\\version.txt", root) < 0) return 1;
    FILE *file;
    if (_wfopen_s(&file, path, L"rt") || !fgetws(version, _countof(version), file) ||
        wcsspn(version, L"0123456789.") != wcslen(version)) {
        fputws(L"Cannot read the Media Toolkit version. Reinstall Media Toolkit.\n", stderr);
        return 1;
    }
    fclose(file);
    if (swprintf(path, _countof(path), L"%ls\\runtime-%ls\\bin\\python.exe", root, version) < 0)
        return 1;

    // Pass through the original Windows argument quoting without invoking a shell.
    const wchar_t *args = GetCommandLineW();
    int quoted = 0;
    while (*args && (quoted || (*args != ' ' && *args != '\t'))) {
        if (*args++ == '"') quoted = !quoted;
    }
    if (swprintf(command, _countof(command),
                 L"\"%ls\" -I -S -B -c \"import sys; sys._media_runtime=True; import media.__main__\"%ls",
                 path, args) < 0) return 1;
    STARTUPINFOW startup = {0};
    startup.cb = sizeof(startup);
    PROCESS_INFORMATION process;
    SetConsoleCtrlHandler(keep_waiting, TRUE);
    if (!CreateProcessW(path, command, NULL, NULL, TRUE, 0, NULL, NULL, &startup, &process)) {
        fputws(L"Cannot start Media Toolkit. Reinstall Media Toolkit.\n", stderr);
        return 1;
    }
    CloseHandle(process.hThread);
    DWORD code = 1;
    if (WaitForSingleObject(process.hProcess, INFINITE) == WAIT_OBJECT_0)
        GetExitCodeProcess(process.hProcess, &code);
    CloseHandle(process.hProcess);
    return (int)code;
}
