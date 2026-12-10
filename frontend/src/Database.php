<?php

declare(strict_types=1);

namespace Vmbackup;

/**
 * The single PDO connection for the web application.
 *
 * Everything that touches MariaDB goes through here: sessions, accounts and the
 * audit log. One connection per request is plenty for a backup appliance, and
 * keeping it in one place means the connection options are set exactly once.
 *
 * Connection failures are wrapped so that no DSN, username or password can
 * reach a rendered page; the driver's message goes to the error log instead.
 */
final class DatabaseException extends \RuntimeException
{
}

final class Database
{
    private ?\PDO $pdo = null;
    private ?string $failure = null;

    public function __construct(private Config $config)
    {
    }

    public function pdo(): \PDO
    {
        if ($this->pdo instanceof \PDO) {
            return $this->pdo;
        }

        if ($this->failure !== null) {
            throw new DatabaseException($this->failure);
        }

        $password = $this->readPassword();

        $options = [
            \PDO::ATTR_ERRMODE => \PDO::ERRMODE_EXCEPTION,
            \PDO::ATTR_DEFAULT_FETCH_MODE => \PDO::FETCH_ASSOC,
            // Real prepared statements: the audit log and account lookups take
            // user-supplied strings, and emulation would let a driver quirk
            // turn one into SQL.
            \PDO::ATTR_EMULATE_PREPARES => false,
            \PDO::ATTR_STRINGIFY_FETCHES => false,
        ];

        if ($this->config->dbTimeout > 0 && defined('\PDO::MYSQL_ATTR_CONNECT_TIMEOUT')) {
            $options[\PDO::MYSQL_ATTR_CONNECT_TIMEOUT] = $this->config->dbTimeout;
        }

        try {
            $pdo = new \PDO(
                $this->config->dbDsn,
                $this->config->dbUser,
                $password,
                $options
            );
            $pdo->exec('SET NAMES utf8mb4');
            $this->pdo = $pdo;
        } catch (\PDOException $error) {
            // Never surface the driver message: it can echo the DSN and user.
            $this->failure = 'The web application cannot reach its database.';
            error_log('vmbackup-web: database connection failed: ' . $error->getMessage());
            throw new DatabaseException($this->failure, 0, $error);
        }

        return $this->pdo;
    }

    /** Cheap liveness probe for diagnostics. Never throws. */
    public function isAvailable(): bool
    {
        try {
            $this->pdo()->query('SELECT 1');

            return true;
        } catch (\Throwable $error) {
            return false;
        }
    }

    public function serverVersion(): string
    {
        try {
            $version = $this->pdo()->query('SELECT VERSION()')->fetchColumn();

            return is_string($version) ? $version : 'unknown';
        } catch (\Throwable $error) {
            return 'unknown';
        }
    }

    private function readPassword(): string
    {
        $file = $this->config->dbPasswordFile;

        if (!@is_file($file)) {
            throw new DatabaseException('The database password file is missing on the server.');
        }

        $contents = @file_get_contents($file);
        if (!is_string($contents)) {
            throw new DatabaseException('The database password file could not be read.');
        }

        return trim($contents);
    }
}
