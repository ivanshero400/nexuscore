<?php

declare(strict_types=1);

/** A read-only HTTP adapter for a generated NexusCore catalog. Requires PHP 8.2+ and PDO SQLite. */
final class NexusCatalogRefusal extends RuntimeException
{
    public function __construct(
        public readonly int $status,
        public readonly string $kind,
        string $message,
        public readonly ?string $field = null,
    ) {
        parent::__construct($message);
    }
}

function nexus_catalog_name(mixed $name): bool
{
    return is_string($name) && preg_match('/\A[a-z][a-z0-9_]{0,47}\z/', $name) === 1;
}

function nexus_catalog_bearer(mixed $token): bool
{
    return is_string($token) && preg_match('#\A[A-Za-z0-9._~+/=\-]{32,128}\z#', $token) === 1;
}

function nexus_catalog_object(string $path, bool $private = false): stdClass
{
    if (!str_starts_with($path, '/')) {
        throw new RuntimeException('Invalid configuration path.');
    }
    clearstatcache(true, $path);
    $initial = @stat($path);
    if ($initial === false || ($initial['mode'] & 0170000) !== 0100000
        || ($private && ($initial['mode'] & 0077) !== 0) || $initial['size'] > 65536) {
        throw new RuntimeException('Invalid configuration file.');
    }
    $stream = @fopen($path, 'rb');
    if ($stream === false) {
        throw new RuntimeException('Unreadable configuration.');
    }
    try {
        $info = fstat($stream);
        if ($info === false || $info['dev'] !== $initial['dev'] || $info['ino'] !== $initial['ino']
            || ($info['mode'] & 0170000) !== 0100000 || ($private && ($info['mode'] & 0077) !== 0) || $info['size'] > 65536) {
            throw new RuntimeException('Invalid configuration file.');
        }
        $raw = stream_get_contents($stream, 65537);
    } finally {
        fclose($stream);
    }
    if ($raw === false || strlen($raw) > 65536) {
        throw new RuntimeException('Invalid configuration size.');
    }
    $object = json_decode($raw, false, 32, JSON_THROW_ON_ERROR);
    if (!$object instanceof stdClass) {
        throw new RuntimeException('Expected configuration object.');
    }
    // json_decode silently replaces duplicate members. Walk real strings and object
    // boundaries in the validated configuration, including escaped member names.
    $pattern = '~[{}]|("(?:[^"\\\\]++|\\\\.)*+")\s*(:)?~s';
    if (preg_match_all($pattern, $raw, $tokens, PREG_SET_ORDER) === false) {
        throw new RuntimeException('Invalid configuration tokens.');
    }
    $stack = [];
    foreach ($tokens as $t) {
        if ($t[0] === '{') {
            $stack[] = [];
        } elseif ($t[0] === '}') {
            array_pop($stack);
        } elseif (isset($t[2])) {
            $name = json_decode($t[1], false, 32, JSON_THROW_ON_ERROR);
            $level = count($stack) - 1;
            if (isset($stack[$level][$name])) {
                throw new RuntimeException('Duplicate configuration member.');
            }
            $stack[$level][$name] = true;
        }
    }
    return $object;
}

function nexus_catalog_manifest(string $directory, string $format): stdClass
{
    $m = nexus_catalog_object($directory . '/manifest.json');
    $members = array_keys(get_object_vars($m));
    sort($members, SORT_STRING);
    if ($members !== ['catalog_sha256', 'definition_digest', 'definition_version', 'format', 'project_id', 'resource', 'scopes']
        || !in_array($format, ['nexuscore.php-catalog.v1', 'nexuscore.laravel-catalog.v1'], true)
        || $m->format !== $format || !nexus_catalog_name($m->resource)
        || !is_string($m->project_id) || !preg_match('/\A[0-9a-f]{24}\z/', $m->project_id)
        || !is_int($m->definition_version) || $m->definition_version < 1
        || !is_string($m->definition_digest) || !preg_match('/\A[0-9a-f]{64}\z/', $m->definition_digest)
        || !is_string($m->catalog_sha256) || !preg_match('/\A[0-9a-f]{64}\z/', $m->catalog_sha256)
        || !$m->scopes instanceof stdClass) {
        throw new RuntimeException('Invalid manifest.');
    }
    $scopes = get_object_vars($m->scopes);
    if (count($scopes) < 1 || count($scopes) > 8) {
        throw new RuntimeException('Invalid scope count.');
    }
    foreach ($scopes as $alias => $fields) {
        if (!nexus_catalog_name($alias) || !is_array($fields) || !array_is_list($fields)
            || count($fields) < 1 || count($fields) > 129 || $fields[0] !== 'id') {
            throw new RuntimeException('Invalid scope.');
        }
        $seen = [];
        foreach ($fields as $field) {
            if (!nexus_catalog_name($field) || isset($seen[$field])) {
                throw new RuntimeException('Invalid scope projection.');
            }
            $seen[$field] = true;
        }
    }
    return $m;
}

function nexus_catalog_keys(stdClass $scopes): array
{
    $path = getenv('NEXUS_CATALOG_KEYS_FILE');
    if ($path === false || $path === '') {
        return [];
    }
    $keys = [];
    foreach (nexus_catalog_object($path, true) as $alias => $token) {
        if (!isset($scopes->{$alias}) || !nexus_catalog_bearer($token)) {
            throw new RuntimeException('Invalid key grant.');
        }
        $digest = hash('sha256', $token);
        if (in_array($digest, $keys, true)) {
            throw new RuntimeException('Duplicate catalog credential.');
        }
        $keys[$alias] = $digest;
    }
    return $keys;
}

function nexus_catalog_database(string $directory, ?string $expected): PDO
{
    $path = $directory . '/catalog.sqlite';
    clearstatcache(true, $path);
    if (!is_file($path) || is_link($path)) {
        throw new RuntimeException('Missing catalog.');
    }
    foreach (['-wal', '-journal', '-shm'] as $suffix) {
        if (file_exists($path . $suffix)) {
            throw new RuntimeException('Expected a finished SQLite snapshot.');
        }
    }
    $stream = @fopen($path, 'rb');
    if ($stream === false) {
        throw new RuntimeException('Catalog unreadable.');
    }
    try {
        $before = fstat($stream);
        if ($before === false || ($before['mode'] & 0170000) !== 0100000 || $before['size'] > (512 << 20)) {
            throw new RuntimeException('Invalid database file.');
        }
        // Readiness verifies the file and its schema. Only authorized data reads
        // verify its full digest, so health polling has constant-size I/O.
        if ($expected !== null) {
            $hash = hash_init('sha256');
            if (hash_update_stream($hash, $stream) !== $before['size'] || !hash_equals($expected, hash_final($hash))) {
                throw new RuntimeException('Catalog digest mismatch.');
            }
        }
        $db = new PDO('sqlite:' . $path, null, null, [
            PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
            PDO::SQLITE_ATTR_OPEN_FLAGS => PDO::SQLITE_OPEN_READONLY,
        ]);
        $db->exec('PRAGMA trusted_schema=OFF');
        $db->exec('PRAGMA query_only=ON');
        $db->beginTransaction();
        $db->query('SELECT scope,id,body FROM entries LIMIT 0')->closeCursor();
        if (version_compare((string)$db->query('SELECT sqlite_version()')->fetchColumn(), '3.38.0', '<')) {
            throw new RuntimeException('SQLite 3.38 or later required.');
        }
        clearstatcache(true, $path);
        $current = @stat($path);
        foreach (['dev', 'ino', 'size', 'mtime', 'ctime'] as $key) {
            if ($current === false || $current[$key] !== $before[$key]) {
                throw new RuntimeException('Catalog replaced during verification.');
            }
        }
        return $db;
    } finally {
        fclose($stream);
    }
}

function nexus_catalog_bad_query(string $field): never
{
    throw new NexusCatalogRefusal(400, 'invalid_input', 'Check the requested fields and query parameters.', $field);
}

function nexus_catalog_integer(string $text, string $field, int $minimum, int $maximum): int
{
    if (!preg_match('/\A[+-]?[0-9]+\z/', $text)) {
        nexus_catalog_bad_query($field);
    }
    $magnitude = ltrim(ltrim($text, '+-'), '0');
    if (strlen($magnitude) > 10) {
        nexus_catalog_bad_query($field);
    }
    $n = (int)$magnitude * (str_starts_with($text, '-') ? -1 : 1);
    if ($n < $minimum || $n > $maximum) {
        nexus_catalog_bad_query($field);
    }
    return $n;
}

function nexus_catalog_options(string $query, array $visible, bool $item): array
{
    if (strlen($query) > 8192) {
        nexus_catalog_bad_query('query');
    }
    $allowed = $item ? ['fields'] : ['fields', 'sort', 'limit', 'offset'];
    $args = [];
    // parse_str discards duplicates and normalizes names. Keep the original pairs.
    foreach (explode('&', $query) as $pair) {
        if ($pair === '') {
            continue;
        }
        [$key, $value] = array_pad(explode('=', $pair, 2), 2, '');
        $key = urldecode($key);
        if (!in_array($key, $allowed, true)) {
            nexus_catalog_bad_query('query');
        }
        if (isset($args[$key])) {
            nexus_catalog_bad_query($key);
        }
        $args[$key] = urldecode($value);
    }
    $fields = isset($args['fields']) ? explode(',', $args['fields']) : $visible;
    $seen = [];
    foreach ($fields as $field) {
        if (!in_array($field, $visible, true) || isset($seen[$field])) {
            nexus_catalog_bad_query(nexus_catalog_name($field) ? $field : 'fields');
        }
        $seen[$field] = true;
    }
    $sort = $args['sort'] ?? 'id';
    if (!in_array($sort, ['id', '-id'], true)) {
        nexus_catalog_bad_query('sort');
    }
    $limit = nexus_catalog_integer($args['limit'] ?? '50', 'limit', 1, 200);
    $offset = nexus_catalog_integer($args['offset'] ?? '0', 'offset', 0, 2147483647);
    return [$fields, $sort, $limit, $offset];
}

function nexus_catalog_page(PDO $db, string $scope, array $visible, array $fields, ?string $id,
                            string $sort, int $limit, int $offset): string
{
    $full = $fields === $visible;
    $values = ['id', "json_extract(body,'$.id')", '(SELECT json_group_array(key) FROM json_each(body))'];
    if ($full) {
        $values[] = 'body';
    } else {
        // Identifiers have passed the manifest allowlist. -> returns JSON text for
        // each value, preserving integer/decimal literals that exceed PHP precision.
        foreach ($fields as $field) {
            $values[] = "body -> '$." . $field . "'";
        }
    }
    $sql = 'SELECT ' . implode(',', $values) . ' FROM entries WHERE scope=:scope';
    $sql .= $id === null ? (' ORDER BY id ' . ($sort === '-id' ? 'DESC' : 'ASC') . ' LIMIT :count OFFSET :offset')
                         : ' AND id=:id';
    $q = $db->prepare($sql);
    $q->bindValue(':scope', $scope, PDO::PARAM_STR);
    if ($id === null) {
        $q->bindValue(':count', $limit, PDO::PARAM_INT);
        $q->bindValue(':offset', $offset, PDO::PARAM_INT);
    } else {
        $q->bindValue(':id', $id, PDO::PARAM_STR);
    }
    $q->execute();
    $expected = $visible;
    sort($expected, SORT_STRING);
    $parts = [];
    $size = 0;
    while (($row = $q->fetch(PDO::FETCH_NUM)) !== false) {
        $actual = json_decode($row[2], true, 8, JSON_THROW_ON_ERROR);
        sort($actual, SORT_STRING);
        if ($row[0] !== $row[1] || $actual !== $expected) {
            throw new RuntimeException('Catalog row differs from grant.');
        }
        if ($full) {
            $body = $row[3];
        } else {
            $members = [];
            foreach ($fields as $index => $field) {
                $value = $row[3 + $index];
                if (!is_string($value)) {
                    throw new RuntimeException('Missing projected value.');
                }
                $members[] = '"' . $field . '":' . $value;
            }
            $body = '{' . implode(',', $members) . '}';
        }
        $size += strlen($body) + 1;
        // Eight source MiB can expand when the exporter escapes Unicode.
        if ($size > (48 << 20)) {
            throw new RuntimeException('Catalog page exceeds supported size.');
        }
        $parts[] = $body;
    }
    if ($id !== null && !$parts) {
        throw new NexusCatalogRefusal(404, 'not_found', 'The requested resource or record was not found.', '');
    }
    return $id === null ? '[' . implode(',', $parts) . ']' : $parts[0];
}

/** Returns [HTTP status, headers, body]. The directory is trusted deployment configuration. */
function nexus_catalog_response(string $directory, string $method, string $requestUri, string $authorization,
                                string $expectedFormat = 'nexuscore.php-catalog.v1'): array
{
    $headers = ['Content-Type' => 'application/json', 'Cache-Control' => 'no-store', 'X-Content-Type-Options' => 'nosniff'];
    try {
        [$rawPath, $query] = array_pad(explode('?', $requestUri, 2), 2, '');
        $path = rawurldecode($rawPath);
        $health = $path === '/healthz';
        if (!$health && !preg_match('#\A/v1/projects/([^/]+)/data/([^/]+)(?:/([^/]+))?\z#', $path, $route)) {
            throw new NexusCatalogRefusal(404, 'not_found', 'The requested route was not found.');
        }
        if ($method !== 'GET' && $method !== 'HEAD') {
            $headers['Allow'] = 'GET, HEAD';
            throw new NexusCatalogRefusal(405, 'method_not_allowed', 'This route accepts reads.');
        }
        if (!$health && !preg_match('#\ABearer ([A-Za-z0-9._~+/=\-]{32,128})\z#i', $authorization, $auth)) {
            $headers['WWW-Authenticate'] = 'Bearer';
            throw new NexusCatalogRefusal(401, 'unauthorized', 'Supply a bearer credential.');
        }
        $m = nexus_catalog_manifest($directory, $expectedFormat);
        $keys = nexus_catalog_keys($m->scopes);
        if ($health) {
            nexus_catalog_database($directory, null);
            return [200, $headers, $method === 'HEAD' ? '' : '{"status":"ok"}'];
        }
        $presented = hash('sha256', $auth[1]);
        $scope = null;
        foreach ($keys as $alias => $digest) {
            if (hash_equals($digest, $presented)) {
                $scope = $alias;
            }
        }
        if ($scope === null || $route[1] !== $m->project_id || $route[2] !== $m->resource) {
            throw new NexusCatalogRefusal(403, 'forbidden', 'Catalog access denied.');
        }
        $id = $route[3] ?? null;
        [$fields, $sort, $limit, $offset] = nexus_catalog_options($query, $m->scopes->{$scope}, $id !== null);
        if ($id !== null) {
            if (!preg_match('/\A[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\z/i', $id)) {
                nexus_catalog_bad_query('id');
            }
            $id = strtolower($id);
        }
        $db = nexus_catalog_database($directory, $m->catalog_sha256);
        $body = nexus_catalog_page($db, $scope, $m->scopes->{$scope}, $fields, $id, $sort, $limit, $offset);
        $headers['Nexus-Definition-Version'] = (string)$m->definition_version;
        return [200, $headers, $method === 'HEAD' ? '' : $body];
    } catch (NexusCatalogRefusal $error) {
        $status = $error->status;
        $detail = ['code' => $error->kind, 'message' => $error->getMessage()];
        if ($error->field !== null) {
            $detail['field'] = $error->field;
        }
    } catch (Throwable) {
        $status = 503;
        $detail = ['code' => 'catalog_unavailable', 'message' => 'The catalog could not be read.'];
    }
    return [$status, $headers, $method === 'HEAD' ? '' : json_encode(['error' => $detail], JSON_THROW_ON_ERROR)];
}
