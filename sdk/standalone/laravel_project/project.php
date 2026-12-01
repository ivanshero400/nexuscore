<?php

declare(strict_types=1);

final class ProjectRequestError extends RuntimeException
{
    public function __construct(public readonly int $status, public readonly string $kind, string $message)
    {
        parent::__construct($message);
    }
}

function project_invalid(string $message): never
{
    throw new ProjectRequestError(400, 'invalid_input', $message);
}

function project_denied(): never
{
    throw new ProjectRequestError(403, 'forbidden', 'This credential does not grant this operation.');
}

function project_missing(): never
{
    throw new ProjectRequestError(404, 'not_found', 'The requested record was not found.');
}

// Decode first so token counting can rely on valid JSON strings and delimiters.
// Count keys across the whole tree to detect a duplicate at any nesting depth,
// including two differently escaped spellings of the same name.
function project_member_count(stdClass|array $node): int
{
    $count = $node instanceof stdClass ? count(get_object_vars($node)) : 0;
    foreach ($node as $value) {
        if (is_array($value) || $value instanceof stdClass) {
            $count += project_member_count($value);
        }
    }
    return $count;
}

function project_json_object(string $raw, bool $query = false): stdClass
{
    $decoded = json_decode($raw, false, 16, JSON_THROW_ON_ERROR);
    if (!$decoded instanceof stdClass) {
        throw new UnexpectedValueException();
    }
    $pattern = '~("(?:[^"\\\\]++|\\\\.)*+"|-?[0-9][0-9.eE+-]*|true|false|null)\s*(:)?~s';
    if (preg_match_all($pattern, $raw, $tokens, PREG_SET_ORDER) === false) {
        throw new UnexpectedValueException();
    }
    $count = 0;
    $filterValue = false;
    foreach ($tokens as $token) {
        if (isset($token[2])) {
            ++$count;
            $filterValue = $query && json_decode($token[1], false, 2, JSON_THROW_ON_ERROR) === 'value';
        } else {
            // Native QueryFilter.Value limits the supplied JSON bytes, even for escaped text.
            if ($filterValue && strlen($token[1]) > 8192) {
                project_invalid('A filter value exceeds the query limit.');
            }
            $filterValue = false;
        }
    }
    if ($count !== project_member_count($decoded)) {
        throw new UnexpectedValueException();
    }
    return $decoded;
}

function project_flat_map(string $raw): array
{
    $map = get_object_vars(project_json_object($raw));
    foreach ($map as $value) {
        if (is_array($value) || is_object($value)) {
            throw new UnexpectedValueException();
        }
    }
    return $map;
}

function project_private_path(string $release, string $setting): array
{
    clearstatcache(true);
    $path = getenv($setting);
    if (!is_string($path) || !str_starts_with($path, '/') || realpath($path) !== $path ||
        str_starts_with($path, $release . '/')) {
        throw new RuntimeException();
    }
    $file = lstat($path);
    $parent = stat(dirname($path));
    if (!$file || !$parent || ($file['mode'] & 0177777) !== 0100600 || $file['nlink'] !== 1 ||
        ($parent['mode'] & 0777) !== 0700) {
        throw new RuntimeException();
    }
    return [$path, $file];
}

function project_grants(string $release, stdClass $policies): array
{
    [$path, $file] = project_private_path($release, 'NEXUS_PROJECT_GRANTS_FILE');
    $input = fopen($path, 'rb');
    if (!$input) {
        throw new RuntimeException();
    }
    try {
        $opened = fstat($input);
        if (!$opened || $opened['ino'] !== $file['ino'] || $opened['dev'] !== $file['dev'] ||
            $opened['mode'] !== $file['mode'] || $opened['nlink'] !== 1) {
            throw new RuntimeException();
        }
        $raw = stream_get_contents($input, 65537);
        if ($raw === false || strlen($raw) > 65536) {
            throw new RuntimeException();
        }
    } finally {
        fclose($input);
    }
    $grants = [];
    foreach (project_flat_map($raw) as $alias => $token) {
        if (!is_string($alias) || !isset($policies->$alias) || !is_string($token) ||
            preg_match('#\A[A-Za-z0-9._~+/=\-]{32,128}\z#', $token) !== 1) {
            throw new RuntimeException();
        }
        $digest = hash('sha256', $token);
        if (isset($grants[$digest])) {
            throw new RuntimeException();
        }
        $grants[$digest] = $alias;
    }
    return $grants;
}

function project_database(string $release): PDO
{
    [$path, $before] = project_private_path($release, 'NEXUS_PROJECT_DB');
    foreach (['-journal', '-shm', '-wal'] as $suffix) {
        $s = @lstat($path . $suffix);
        if ($s !== false && (($s['mode'] & 0170077) !== 0100000 || $s['nlink'] > 1)) {
            throw new RuntimeException();
        }
    }
    $db = new PDO('sqlite:' . $path, null, null, [
        PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
        PDO::SQLITE_ATTR_OPEN_FLAGS => PDO::SQLITE_OPEN_READWRITE,
        PDO::SQLITE_ATTR_EXTENDED_RESULT_CODES => true,
    ]);
    $db->exec('PRAGMA busy_timeout=5000; PRAGMA trusted_schema=OFF; PRAGMA foreign_keys=ON; PRAGMA synchronous=FULL');
    if ($db->query('PRAGMA foreign_keys')->fetchColumn() !== 1 ||
        !in_array($db->query('PRAGMA journal_mode')->fetchColumn(), ['delete', 'wal', 'truncate', 'persist'], true)) {
        throw new RuntimeException();
    }
    clearstatcache(true, $path);
    $current = lstat($path);
    if (!$current || $before['dev'] !== $current['dev'] || $before['ino'] !== $current['ino']
        || $before['mode'] !== $current['mode'] || $current['nlink'] !== 1) {
        throw new RuntimeException();
    }
    return $db;
}

function project_quote(string $name): string
{
    if (preg_match('/\A[a-z][a-z0-9_]{0,47}\z/', $name) !== 1) {
        throw new RuntimeException();
    }
    return '"' . $name . '"';
}

function project_options(string $query, array $visible, bool $list): array
{
    $options = [];
    if ($query !== '') {
        foreach (explode('&', $query) as $pair) {
            if (preg_match('/%(?![0-9a-fA-F]{2})/', $pair)) {
                project_invalid('Invalid URL encoding.');
            }
            [$key, $value] = array_pad(explode('=', $pair, 2), 2, '');
            $key = urldecode($key);
            if (isset($options[$key]) || ($key !== 'fields' && (!$list || !in_array($key, ['limit', 'offset'], true)))) {
                project_invalid('Unsupported or repeated query parameter.');
            }
            $options[$key] = urldecode($value);
        }
    }
    $fields = isset($options['fields']) ? explode(',', $options['fields']) : $visible;
    if (array_diff($fields, $visible) || count($fields) !== count(array_unique($fields, SORT_STRING))) {
        project_invalid('Select available fields only once.');
    }
    $page = [];
    foreach (['limit' => [50, 1, 200], 'offset' => [0, 0, 2147483647]] as $key => [$default, $min, $max]) {
        $v = $options[$key] ?? (string)$default;
        if (!preg_match('/\A[+]?[0-9]+\z/', $v) || (int)$v < $min || (int)$v > $max) {
            project_invalid('Invalid page limit or offset.');
        }
        $page[] = (int)$v;
    }
    return [$fields, ...$page];
}

function project_uuid(mixed $value): string
{
    if (!is_string($value) || !preg_match('/\A[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\z/i', $value)) {
        project_invalid('A UUID is required.');
    }
    return strtolower($value);
}

function project_input_value(stdClass $f, mixed $v): mixed
{
    if ($v === null && !$f->required) {
        return null;
    }
    if ($f->type === 'uuid') {
        return project_uuid($v);
    }
    $valid = match ($f->type) {
        'integer' => is_int($v),
        'boolean' => is_bool($v),
        'text' => is_string($v) && !str_contains($v, "\0"),
        default => throw new RuntimeException(),
    };
    if (!$valid) {
        project_invalid('A field value does not match its declared type.');
    }
    return $v;
}

function project_bound(PDO $db, string $sql, array $values): PDOStatement
{
    $q = $db->prepare($sql);
    foreach (array_values($values) as $i => $v) {
        $type = match (true) {
            $v === null => PDO::PARAM_NULL,
            is_bool($v), is_int($v) => PDO::PARAM_INT,
            is_string($v) => PDO::PARAM_STR,
            default => throw new RuntimeException(),
        };
        $q->bindValue($i + 1, is_bool($v) ? (int)$v : $v, $type);
    }
    $q->execute();
    return $q;
}

function project_records(PDO $db, string $resource, stdClass $fields, stdClass $grant, string $method,
                         ?string $id, string $query, array $body): string
{
    $table = '"r_' . trim(project_quote($resource), '"') . '"';
    $visible = ['id'];
    foreach ($fields as $name => $definition) {
        if (!$definition->private && in_array($name, $grant->fields, true)) {
            $visible[] = $name;
        }
    }
    $list = $method === 'GET' && $id === null;
    [$selected, $limit, $offset] = project_options($query, $visible, $list);
    $columns = implode(',', array_map('project_quote', $selected));
    $match = (array)$grant->match;
    $where = [];
    $params = [];
    if ($id !== null) {
        $where[] = '"id" = ?';
        $params[] = $id;
    }
    foreach ($match as $name => $value) {
        $where[] = project_quote($name) . ' = ?';
        $params[] = $value;
    }
    $condition = $where ? ' WHERE ' . implode(' AND ', $where) : '';
    if ($method === 'GET') {
        $sql = "SELECT $columns FROM $table" . $condition;
        if ($list) {
            $sql .= " ORDER BY id LIMIT $limit OFFSET $offset";
        }
    } elseif ($method === 'DELETE') {
        $sql = "DELETE FROM $table" . $condition . ' RETURNING id';
    } else {
        $attrs = [];
        foreach ($body as $name => $value) {
            if ($name === 'id' || !in_array($name, $visible, true) || array_key_exists($name, $match)) {
                project_invalid('This field is unavailable for writing.');
            }
            $attrs[$name] = project_input_value($fields->$name, $value);
        }
        if ($method === 'POST') {
            $attrs += $match;
            foreach ($fields as $name => $f) {
                if ($f->required && !array_key_exists($name, $attrs)) {
                    project_invalid('A required field is missing.');
                }
            }
            $attrs['id'] = (string) Illuminate\Support\Str::uuid();
            $names = implode(',', array_map('project_quote', array_keys($attrs)));
            $slots = implode(',', array_fill(0, count($attrs), '?'));
            $sql = "INSERT INTO $table ($names) VALUES ($slots) RETURNING $columns";
            $params = array_values($attrs);
        } else {
            if (!$attrs) {
                project_invalid('Supply at least one field to update.');
            }
            $set = array_map(static fn(string $key): string => project_quote($key) . ' = ?', array_keys($attrs));
            $sql = "UPDATE $table SET " . implode(',', $set) . $condition . " RETURNING $columns";
            $params = [...array_values($attrs), ...$params];
        }
    }
    $statement = project_bound($db, $sql, $params);
    $rows = [];
    $size = 2;
    while ($row = $statement->fetch(PDO::FETCH_ASSOC)) {
        foreach ($row as $key => $value) {
            if ($key !== 'id' && $value !== null && $fields->$key->type === 'boolean') {
                $row[$key] = (bool)$value;
            }
        }
        $encoded = json_encode($row, JSON_THROW_ON_ERROR | JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        $size += strlen($encoded) + 1;
        if ($size > (4 << 20)) {
            throw new ProjectRequestError(413, 'response_too_large', 'Select fewer fields or a smaller page.');
        }
        $rows[] = $encoded;
    }
    if (!$list && !$rows) {
        project_missing();
    }
    return $list ? '[' . implode(',', $rows) . ']' : $rows[0];
}

function project_query_page(PDO $db, stdClass $profile, string $role, string $digest, string $fingerprint,
                            stdClass $body): string
{
    require_once __DIR__ . '/related.php';
    require_once __DIR__ . '/query_cursor.php';
    $cursor = $body->cursor ?? '';
    $resource = $body->resource ?? '';
    if (!is_string($cursor) || !is_string($resource)) {
        throw new ProjectRequestError(400, 'invalid_request', 'Check the resource and cursor types.');
    }
    unset($body->cursor);
    if (($body->limit ?? 0) === 0) {
        $body->limit = 25;
    }
    try {
        $binding = project_cursor_binding($fingerprint, $digest, $role, $body);
    } catch (JsonException) {
        project_invalid('Query values must be representable as JSON.');
    }
    $key = null;
    $after = '';
    if ($cursor !== '') {
        $key = project_cursor_key($db);
        $after = project_open_cursor($key, $binding, $cursor);
    }
    [$items, $anchor] = project_query($db, $profile, $role, $resource, $body, $after);
    $out = '{"items":' . $items;
    if ($anchor !== null) {
        $next = project_seal_cursor($key ?? project_cursor_key($db), $binding, $anchor);
        $out .= ',"next_cursor":' . json_encode($next, JSON_THROW_ON_ERROR);
    }
    return $out . '}';
}

function project_response(string $release, string $method, string $uri, string $auth, bool $unsupportedHeaders, string $raw): array
{
    $headers = ['Content-Type' => 'application/json', 'Cache-Control' => 'no-store', 'X-Content-Type-Options' => 'nosniff'];
    try {
        [$path, $query] = array_pad(explode('?', $uri, 2), 2, '');
        $health = $path === '/healthz';
        if (!$health && !preg_match('#\A/v1/projects/([0-9a-f]{24})/(query|data/([a-z][a-z0-9_]{0,47})(?:/([^/]+))?)\z#', $path, $route)) {
            project_missing();
        }
        $manifest = file_get_contents($release . '/manifest.json', false, null, 0, (8 << 20) + 1);
        if ($manifest === false || strlen($manifest) > (8 << 20)) {
            throw new RuntimeException();
        }
        $m = json_decode($manifest, false, 64, JSON_THROW_ON_ERROR);
        if ($m->format !== 'nexuscore.laravel-project.v1') {
            throw new RuntimeException();
        }
        $grants = project_grants($release, $m->profile->policies);
        $joined = !$health && $route[2] === 'query';
        $write = !$joined && $method !== 'GET';
        if ($health) {
            if ($method !== 'GET' || $query !== '' || $raw !== '') {
                project_invalid('Use GET /healthz without parameters.');
            }
        } else {
            $project = $route[1];
            if ($project !== $m->project_id) {
                project_denied();
            }
            if (!preg_match('#\ABearer ([A-Za-z0-9._~+/=\-]{32,128})\z#', $auth, $token)) {
                throw new ProjectRequestError(401, 'unauthorized', 'A bearer credential is required.');
            }
            $digest = hash('sha256', $token[1]);
            $role = $grants[$digest] ?? null;
            if ($role === null) {
                project_denied();
            }
            if (!$joined) {
                $resource = $route[3];
                $id = $route[4] ?? null;
                $grant = $m->profile->policies->$role->$resource ?? null;
                if (!$grant || !in_array($method, $grant->methods, true)) {
                    project_denied();
                }
                if (($method === 'POST' && $id !== null) || (in_array($method, ['PATCH', 'DELETE'], true) && $id === null)) {
                    project_invalid('Select the correct record or collection endpoint.');
                }
                if ($id !== null) {
                    $id = project_uuid($id);
                }
            }
            if ($unsupportedHeaders) {
                project_invalid('Idempotency, conditional requests, ranges and method overrides are unsupported.');
            }
            if ($joined) {
                if ($method !== 'POST') {
                    $headers['Allow'] = 'POST';
                    throw new ProjectRequestError(405, 'method_not_allowed', 'Use POST for a relationship query.');
                }
                if ($query !== '') {
                    project_invalid('Supply query parameters in the JSON body.');
                }
                try {
                    $queryBody = project_json_object($raw, true);
                } catch (JsonException | UnexpectedValueException) {
                    throw new ProjectRequestError(400, 'invalid_request', 'Supply a JSON object with distinct keys.');
                }
            } else {
                $body = [];
                if ($method === 'POST' || $method === 'PATCH') {
                    try {
                        $body = project_flat_map($raw);
                    } catch (JsonException | UnexpectedValueException) {
                        project_invalid('Supply a JSON object containing unique scalar fields.');
                    }
                } elseif ($raw !== '') {
                    project_invalid('This endpoint does not accept a body.');
                }
            }
        }
        $db = project_database($release);
        $db->exec($write ? 'BEGIN IMMEDIATE' : 'BEGIN');
        try {
            $identity = $db->query('SELECT project_id,definition_version,definition_digest,manifest_sha256 FROM nexus_project WHERE singleton=1')->fetchAll(PDO::FETCH_NUM);
            $fingerprint = hash('sha256', $manifest);
            if ($identity !== [[$m->project_id, $m->definition_version, $m->definition_digest, $fingerprint]]) {
                throw new RuntimeException();
            }
            if (!$health && (project_grants($release, $m->profile->policies)[$digest] ?? null) !== $role) {
                project_denied();
            }
            if ($health) {
                $out = '{"status":"ok"}';
            } elseif ($joined) {
                $out = project_query_page($db, $m->profile, $role, $digest, $fingerprint, $queryBody);
            } else {
                $out = project_records($db, $resource, $m->profile->resources->$resource->fields,
                    $grant, $method, $id, $query, $body);
            }
            $db->exec('COMMIT');
        } catch (Throwable $error) {
            $db->exec('ROLLBACK');
            // SQLITE_CONSTRAINT_FOREIGNKEY covers missing and still-referenced records.
            if ($error instanceof PDOException && ($error->errorInfo[1] ?? null) === 787) {
                throw new ProjectRequestError(409, 'constraint_conflict',
                    'The operation conflicts with a uniqueness or relationship constraint.');
            }
            throw $error;
        }
        $headers['Nexus-Definition-Version'] = (string)$m->definition_version;
        return [200, $headers, $out];
    } catch (ProjectRequestError $e) {
        $code = $e->kind;
        $message = $e->getMessage();
        $status = $e->status;
    } catch (Throwable) {
        $code = 'project_unavailable';
        $message = 'The project service is unavailable.';
        $status = 503;
    }
    return [$status, $headers, $method === 'HEAD' ? '' : json_encode(['error' => ['code' => $code, 'message' => $message]], JSON_THROW_ON_ERROR)];
}
