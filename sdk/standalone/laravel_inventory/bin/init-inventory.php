<?php

declare(strict_types=1);

// This is an operator command. HTTP workers always require an existing database.
if (PHP_SAPI !== 'cli' || $argc !== 1) {
    exit(1);
}
ini_set('display_errors', '0');
umask(0077);

function inventory_init_target(string $root): string
{
    $path = getenv('NEXUS_INVENTORY_DB');
    if (!is_string($path) || !str_starts_with($path, '/') || str_ends_with($path, '/')) {
        throw new DomainException('Set NEXUS_INVENTORY_DB to an absolute path for a new database.');
    }
    $parent = realpath(dirname($path));
    $name = basename($path);
    if ($parent === false || !is_dir($parent) || $parent === $root || str_starts_with($parent.'/', $root.'/')
        || ($perms = fileperms($parent)) === false || ($perms & 0077) !== 0) {
        throw new DomainException('Choose an existing private state directory (mode 0700) outside the release.');
    }
    if ($name === '.' || $name === '..' || preg_match('/[\x00-\x1f\x7f]|-(?:journal|wal|shm)$/D', $name)) {
        throw new DomainException('Choose a database filename reserved for this service.');
    }
    $target = rtrim($parent, '/').'/'.$name;
    if ($target !== $path || str_starts_with($name, '.inventory-init-')) {
        throw new DomainException('Use a canonical path and a filename reserved for this database.');
    }
    foreach (['-journal', '-wal', '-shm'] as $suffix) {
        if (file_exists($target.$suffix) || is_link($target.$suffix)) {
            throw new DomainException('The database or an associated SQLite file already exists.');
        }
    }
    return $target;
}

function inventory_verify_copy(string $file, stdClass $manifest): void
{
    if (hash_file('sha256', $file) !== $manifest->seed_sha256) {
        throw new DomainException('The seed digest differs from the release manifest.');
    }
    $db = new PDO('sqlite:'.$file, null, null, [
        PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
        PDO::SQLITE_ATTR_OPEN_FLAGS => PDO::SQLITE_OPEN_READONLY,
    ]);
    $db->exec('PRAGMA trusted_schema=OFF');
    $db->exec('PRAGMA query_only=ON');
    if ($db->query('SELECT dataset_id FROM meta LIMIT 2')->fetchAll(PDO::FETCH_COLUMN) !== [$manifest->dataset_id]
        || $db->query('PRAGMA integrity_check(1)')->fetchColumn() !== 'ok'
        || $db->query('PRAGMA foreign_key_check')->fetch() !== false
        || $db->query('SELECT id FROM reservations LIMIT 1')->fetch() !== false
        || $db->query('SELECT reservation_id FROM receipts LIMIT 1')->fetch() !== false) {
        throw new DomainException('The seed failed its identity or database integrity checks.');
    }
}

function inventory_finish_publication(string $target, string $prefix, stdClass $manifest): void
{
    // A killed publisher can leave its temporary name linked to the final name.
    // Accept only that exact empty seed while there are exactly two links.
    $before = lstat($target);
    if ($before === false || ($before['mode'] & 0170777) !== 0100600 || $before['nlink'] !== 2) {
        throw new DomainException('The database already exists.');
    }
    $file = @fopen($target, 'rb');
    if (!$file) {
        throw new DomainException('The existing database could not be inspected.');
    }
    try {
        if (!flock($file, LOCK_EX | LOCK_NB)) {
            throw new DomainException('Another initializer is active.');
        }
        $info = fstat($file);
        if ($info['ino'] !== $before['ino'] || $info['dev'] !== $before['dev'] || $info['nlink'] !== 2) {
            throw new DomainException('The existing database changed during inspection.');
        }
        foreach (new DirectoryIterator(dirname($target)) as $entry) {
            if (!str_starts_with($entry->getFilename(), $prefix)
                || !preg_match('/^[0-9a-f]{32}$/D', substr($entry->getFilename(), strlen($prefix)))) {
                continue;
            }
            $alias = $entry->getPathname();
            $stat = lstat($alias);
            if ($stat && $stat['dev'] === $info['dev'] && $stat['ino'] === $info['ino']) {
                inventory_verify_copy($target, $manifest);
                if (!unlink($alias)) {
                    throw new DomainException('The incomplete publication could not be finished.');
                }
                return;
            }
        }
        throw new DomainException('The existing database has unrelated filesystem links.');
    } finally {
        fclose($file);
    }
}

function inventory_initialize(string $root): void
{
    $target = inventory_init_target($root);
    $manifest = nexus_inventory_manifest($root);
    $parent = dirname($target);
    $prefix = '.inventory-init-'.hash('sha256', $target.'|'.$manifest->dataset_id).'-';
    if (file_exists($target) || is_link($target)) {
        inventory_finish_publication($target, $prefix, $manifest);
    } else {
        inventory_publish_seed($root, $target, $prefix, $manifest);
    }
    $directory = fopen($parent, 'r');
    if (!$directory || !fsync($directory)) {
        throw new DomainException('The database was created, but the directory sync could not be confirmed.');
    }
    fclose($directory);
}

function inventory_publish_seed(string $root, string $target, string $prefix, stdClass $manifest): void
{
    $temp = dirname($target).'/'.$prefix.bin2hex(random_bytes(16));
    $file = @fopen($temp, 'x+b');
    if ($file === false) {
        throw new DomainException('A private temporary database could not be created.');
    }
    try {
        if (!flock($file, LOCK_EX | LOCK_NB)) {
            throw new DomainException('The temporary database could not be locked.');
        }
        $seed = @fopen($root.'/seed.sqlite', 'rb');
        if ($seed === false) {
            throw new DomainException('The inventory seed could not be opened.');
        }
        try {
            $info = fstat($seed);
            if (!$info || ($info['mode'] & 0170000) !== 0100000 || $info['size'] < 1 || $info['size'] > (512 << 20)
                || stream_copy_to_stream($seed, $file, $info['size'] + 1) !== $info['size']
                || !fflush($file) || !fsync($file)) {
                throw new DomainException('The seed could not be copied to private storage.');
            }
        } finally {
            fclose($seed);
        }
        inventory_verify_copy($temp, $manifest);
        // link() publishes the fully checked file only if the destination is absent.
        if (!@link($temp, $target)) {
            throw new DomainException('Initialization requires an unused path on a filesystem supporting hard links.');
        }
    } finally {
        unlink($temp);
        fclose($file);
    }
}

try {
    require_once dirname(__DIR__).'/inventory.php';
    inventory_initialize(dirname(__DIR__));
    fwrite(STDOUT, "Inventory database initialized.\n");
} catch (DomainException $error) {
    fwrite(STDERR, $error->getMessage()."\n");
    exit(1);
} catch (Throwable $error) {
    fwrite(STDERR, "The inventory database could not be initialized.\n");
    exit(1);
}
