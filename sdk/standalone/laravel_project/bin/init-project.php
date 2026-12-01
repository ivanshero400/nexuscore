<?php

declare(strict_types=1);

// Run locally once per installation, before starting any HTTP workers.
if (PHP_SAPI !== 'cli' || $argc !== 1) {
    exit(1);
}
umask(0077);
ini_set('display_errors', '0');

function projectDatabaseTarget(string $root): string
{
    $path = getenv('NEXUS_PROJECT_DB');
    if (!is_string($path) || !str_starts_with($path, '/') || preg_match('/[\x00-\x1f\x7f]/D', $path)) {
        throw new DomainException('Set NEXUS_PROJECT_DB to a canonical absolute database path.');
    }
    $name = basename($path);
    $dir = realpath(dirname($path));
    if ($dir === false || !is_dir($dir) || (fileperms($dir) & 0777) !== 0700
        || $path !== $dir.'/'.$name || $dir === $root || str_starts_with($dir.'/', $root.'/')
        || $name === '.' || $name === '..' || str_starts_with($name, '.project-init-')
        || preg_match('/-(?:wal|shm|journal)$/D', $name)) {
        throw new DomainException('Choose a fresh filename inside a private 0700 directory outside the application.');
    }
    return $path;
}

function projectCreateDatabase(string $root): void
{
    $target = projectDatabaseTarget($root);
    $dir = dirname($target);
    $raw = file_get_contents($root.'/manifest.json');
    $manifest = json_decode($raw, false, 160, JSON_THROW_ON_ERROR);
    $sql = file_get_contents($root.'/database/migrations/001_initial.sql');
    if (($manifest->format ?? '') !== 'nexuscore.laravel-project.v1'
        || !preg_match('/^[a-f0-9]{24}$/D', $manifest->project_id ?? '')
        || !is_int($manifest->definition_version ?? null) || $manifest->definition_version < 1
        || !preg_match('/^[a-f0-9]{64}$/D', $manifest->definition_digest ?? '')
        || !is_string($sql) || hash('sha256', $sql) !== ($manifest->migration_sha256 ?? null)) {
        throw new DomainException('Check the release manifest and initial migration against the trusted archive.');
    }
    $fingerprint = hash('sha256', $raw);
    $prefix = '.project-init-'.hash('sha256', $target.'|'.$fingerprint).'-';
    $directory = fopen($dir, 'rb');
    if (!$directory || !flock($directory, LOCK_EX)) {
        throw new DomainException('Could not lock the private database directory.');
    }
    try {
        foreach (['-wal', '-shm', '-journal'] as $suffix) {
            if (@lstat($target.$suffix) !== false) {
                throw new DomainException('The database has an existing SQLite journal or WAL.');
            }
        }
        clearstatcache();
        $info = @lstat($target);
        if ($info !== false) {
            // Recover the only ambiguous interval: the published file still has its staging link.
            if (($info['mode'] & 0170777) !== 0100600 || $info['nlink'] !== 2) {
                throw new DomainException('Database already exists. Keep the existing data or use a fresh path.');
            }
            projectFinishPublication($dir, $prefix, $info, $target, $fingerprint);
        } else {
            projectPublish($dir, $prefix, $target, $manifest, $fingerprint, $sql);
        }
        if (!fsync($directory)) {
            throw new DomainException('Database published. Directory sync could not be confirmed.');
        }
    } finally {
        fclose($directory);
    }
}

function projectFinishPublication(string $dir, string $prefix, array $info, string $target, string $fingerprint): void
{
    foreach (new DirectoryIterator($dir) as $entry) {
        $name = $entry->getFilename();
        if (!str_starts_with($name, $prefix) || !preg_match('/^[a-f0-9]{32}$/D', substr($name, strlen($prefix)))) {
            continue;
        }
        $stat = lstat($entry->getPathname());
        if ($stat !== false && $stat['dev'] === $info['dev'] && $stat['ino'] === $info['ino']) {
            $db = new PDO('sqlite:'.$target, null, null, [PDO::SQLITE_ATTR_OPEN_FLAGS => PDO::SQLITE_OPEN_READONLY]);
            $db->exec('PRAGMA trusted_schema=OFF');
            if ($db->query('SELECT manifest_sha256 FROM nexus_project')->fetchAll(PDO::FETCH_COLUMN) === [$fingerprint]
                && $db->query('PRAGMA integrity_check(1)')->fetchColumn() === 'ok' && unlink($entry->getPathname())) {
                return;
            }
            break;
        }
    }
    throw new DomainException('Existing database has unrelated links or belongs to another release.');
}

function projectPublish(string $dir, string $prefix, string $target, stdClass $manifest, string $fingerprint, string $sql): void
{
    $temp = $dir.'/'.$prefix.bin2hex(random_bytes(16));
    $file = fopen($temp, 'x+b');
    if (!$file) {
        throw new DomainException('Could not create the private staging file.');
    }
    try {
        $db = new PDO('sqlite:'.$temp, null, null, [PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION]);
        $db->exec('PRAGMA trusted_schema=OFF');
        $db->exec('PRAGMA synchronous=FULL');
        $db->beginTransaction();
        $db->exec($sql);
        $insert = $db->prepare('INSERT INTO nexus_project(singleton, project_id, definition_version, definition_digest, manifest_sha256) VALUES(1,?,?,?,?)');
        $insert->execute([$manifest->project_id, $manifest->definition_version, $manifest->definition_digest, $fingerprint]);
        $secret = $db->prepare('INSERT INTO nexus_query_cursor(singleton, key) VALUES(1,?)');
        $secret->bindValue(1, random_bytes(32), PDO::PARAM_LOB);
        $secret->execute();
        $db->commit();
        if ($db->query('PRAGMA integrity_check(1)')->fetchColumn() !== 'ok') {
            throw new DomainException('The new database failed its integrity check.');
        }
        unset($secret, $insert, $db);
        if (!fsync($file) || !link($temp, $target)) {
            throw new DomainException('The new database could not be published at the chosen path.');
        }
    } finally {
        fclose($file);
        unlink($temp);
    }
}

try {
    projectCreateDatabase(dirname(__DIR__));
    fwrite(STDOUT, "Project database initialized.\n");
} catch (DomainException $error) {
    fwrite(STDERR, $error->getMessage()."\n");
    exit(1);
} catch (Throwable $error) {
    fwrite(STDERR, "The project database could not be initialized.\n");
    exit(1);
}
