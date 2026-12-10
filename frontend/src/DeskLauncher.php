<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * The Windows launcher an operator double-clicks to reach a restore desk's
 * desktop: it opens the SSH tunnel with their key (the desk's host key pinned),
 * starts Remote Desktop through it and closes the tunnel when Remote Desktop
 * exits. The same file as deploy/restore-workstation/operator/, filled in for
 * one desk and one key; CRLF, because cmd.exe needs it.
 */
final class DeskLauncher
{
    /** Where the operator keeps the private key, as the launcher spells it. */
    public static function keyFileName(string $desk, string $keyId): string
    {
        return 'bootfact-' . self::safe($desk) . '-' . self::safe($keyId);
    }

    public static function fileName(string $desk): string
    {
        return 'connect-' . self::safe($desk) . '.bat';
    }

    /**
     * @param string $hostKey the desk's "ssh-ed25519 AAAA..." host key; empty when the
     *                        desk has not reported it, and then the launcher refuses to run
     * @param int    $sshPort where the desk's SSH answers at $address: 22, or a port of the
     *                        Docker host a desk in a container is published on
     */
    public static function render(string $desk, string $address, string $hostKey, string $keyId, int $port = 13389,
                                  int $sshPort = 22): string
    {
        $sshPort = $sshPort >= 1 && $sshPort <= 65535 ? $sshPort : 22;
        // OpenSSH looks a host up as [address]:port when the port is not 22.
        $known = $sshPort === 22 ? '%DESK_ADDR%' : '[%DESK_ADDR%]:' . $sshPort;
        $portOption = $sshPort === 22 ? '' : '-p ' . $sshPort . ' ';
        // One port per desk (launcher_port in config.yaml): Windows keeps saved
        // passwords and trusted certificates by address, so two desks must not share one.
        $port = $port >= 1024 && $port <= 65535 ? $port : 13389;
        $desk = self::safe($desk);
        $address = preg_match('/\A[A-Za-z0-9.:-]{1,253}\z/', $address) === 1 ? $address : '';
        $hostKey = preg_match('/\Assh-ed25519 [A-Za-z0-9+\/=]{20,}\z/', $hostKey) === 1 ? $hostKey : '';
        $key = '%USERPROFILE%\\.ssh\\' . self::keyFileName($desk, $keyId);
        $lines = [
            '@echo off',
            'rem Bootfact Backup: open ' . $desk . '\'s desktop through your tunnel key.',
            'rem',
            'rem The desk\'s RDP listens on its own 127.0.0.1 only, so this opens an SSH tunnel',
            'rem (as the "tunnel" account, with your key), then Remote Desktop through it, and',
            'rem closes the tunnel when Remote Desktop exits. The desktop still asks for the',
            'rem desk account\'s password. Needs the Windows OpenSSH client (ssh.exe).',
            'setlocal',
            '',
            'set "DESK=' . $desk . '"',
            'set "DESK_ADDR=' . $address . '"',
            'rem The desk\'s own host key, as the manager received it: a different one means you',
            'rem are not talking to the desk, and ssh refuses to connect.',
            'set "DESK_HOSTKEY=' . $hostKey . '"',
            'rem Your private key for this desk (key ' . self::safe($keyId) . ').',
            'set "KEY=' . $key . '"',
            'set "LOCAL_PORT=' . $port . '"',
            '',
            'set "TITLE=Bootfact tunnel %DESK%"',
            'set "KNOWN=%TEMP%\\bootfact-%DESK%.known_hosts"',
            '',
            'if "%DESK_HOSTKEY%"=="" (echo This launcher has no host key for %DESK%; ask the administrator for a new one.& pause & exit /b 1)',
            'where ssh >nul 2>&1 || (echo The OpenSSH client is not installed: Settings, Apps, Optional features, OpenSSH Client.& pause & exit /b 1)',
            'rem A key saved beside this launcher (both downloaded together) moves to its place.',
            'for %%F in ("%KEY%") do (set "KEYDIR=%%~dpF" & set "KEYNAME=%%~nxF")',
            'if /i "%~dp0"=="%KEYDIR%" goto keyplaced',
            'if not exist "%~dp0%KEYNAME%" goto keyplaced',
            'if not exist "%KEYDIR%" mkdir "%KEYDIR%" || (echo Could not create %KEYDIR%.& pause & exit /b 1)',
            'if exist "%KEY%" (',
            '  fc /b "%~dp0%KEYNAME%" "%KEY%" >nul && (del "%~dp0%KEYNAME%" & goto keyplaced)',
            '  echo A different key is already at %KEY%; the one beside this launcher was left where it is.& pause & exit /b 1',
            ')',
            'move "%~dp0%KEYNAME%" "%KEY%" >nul || (echo Could not move the key to %KEY%.& pause & exit /b 1)',
            'echo Moved your key to %KEY%.',
            ':keyplaced',
            'if not exist "%KEY%" (echo Your key is not at %KEY%. Save it there, or edit KEY at the top of this file.& pause & exit /b 1)',
            'rem Windows OpenSSH ignores a key others can read, and a downloaded file inherits',
            'rem its folder\'s permissions: keep it yours alone.',
            'icacls "%KEY%" /inheritance:r /grant:r "%USERNAME%:F" >nul || (echo Could not limit %KEY% to %USERNAME%.& pause & exit /b 1)',
            'netstat -an | findstr /c:"127.0.0.1:%LOCAL_PORT% " | findstr LISTENING >nul && (echo Port %LOCAL_PORT% is already in use: is a tunnel window still open?& pause & exit /b 1)',
            '',
            '> "%KNOWN%" echo ' . $known . ' %DESK_HOSTKEY%',
            '',
            'rem Its own window: a key passphrase is asked there, and an error stays readable.',
            'start "%TITLE%" cmd /c ssh -N ' . $portOption . '-i "%KEY%" -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o "UserKnownHostsFile=%KNOWN%" -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -L %LOCAL_PORT%:127.0.0.1:3389 tunnel@%DESK_ADDR% ^|^| pause',
            '',
            'echo Opening the tunnel to %DESK% ...',
            'for /l %%i in (1,1,60) do (',
            '  netstat -an | findstr /c:"127.0.0.1:%LOCAL_PORT% " | findstr LISTENING >nul && goto open',
            '  timeout /t 1 /nobreak >nul',
            ')',
            'echo The tunnel did not open within a minute; see the "%TITLE%" window.',
            'pause',
            'exit /b 1',
            '',
            ':open',
            'start "" /wait mstsc /v:127.0.0.1:%LOCAL_PORT%',
            'taskkill /fi "WINDOWTITLE eq %TITLE%*" /t /f >nul 2>&1',
            'echo Tunnel closed.',
            'endlocal',
        ];

        return implode("\r\n", $lines) . "\r\n";
    }

    /** Names reach a batch file and a file name: letters, digits, dot, dash, underscore only. */
    private static function safe(string $value): string
    {
        return (string) preg_replace('/[^A-Za-z0-9._-]/', '', $value);
    }
}
