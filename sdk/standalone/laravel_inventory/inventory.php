<?php

declare(strict_types=1);

final class NexusInventoryRefusal extends RuntimeException
{
    public function __construct(
        public readonly int $status,
        public readonly string $kind,
        string $message,
    ) {
        parent::__construct($message);
    }
}

/** JSON objects must have a single interpretation, including escaped property names. */
function nexus_inventory_object(string $raw): stdClass
{
    $object = json_decode($raw, false, 16, JSON_BIGINT_AS_STRING | JSON_THROW_ON_ERROR);
    if (!$object instanceof stdClass) {
        throw new UnexpectedValueException('Expected object.');
    }
    // PHP's decoder keeps the last duplicate. Read token boundaries from the
    // already validated JSON to check each object's decoded member names.
    $pattern = '~[{}]|("(?:[^"\\\\]++|\\\\.)*+")\\s*(:)?~s';
    if (preg_match_all($pattern, $raw, $tokens, PREG_SET_ORDER) === false) {
        throw new UnexpectedValueException('Invalid object tokens.');
    }
    $objects = [];
    foreach ($tokens as $token) {
        if ($token[0] === '{') {
            $objects[] = [];
        } elseif ($token[0] === '}') {
            array_pop($objects);
        } elseif (isset($token[2])) {
            $field = json_decode($token[1], false, 16, JSON_THROW_ON_ERROR);
            $level = count($objects) - 1;
            if (isset($objects[$level][$field])) {
                throw new UnexpectedValueException('Duplicate member.');
            }
            $objects[$level][$field] = true;
        }
    }
    return $object;
}

function nexus_inventory_members(stdClass $object, array $expected): bool
{
    $actual = array_keys(get_object_vars($object));
    sort($actual, SORT_STRING);
    sort($expected, SORT_STRING);
    return $actual === $expected;
}

function nexus_inventory_name(mixed $name): bool
{
    return is_string($name) && preg_match('/\A[a-z][a-z0-9_]{0,47}\z/', $name) === 1;
}

function nexus_inventory_config(string $path, bool $private): stdClass
{
    clearstatcache(true, $path);
    $before = str_starts_with($path, '/') ? @lstat($path) : false;
    if ($before === false || ($before['mode'] & 0170000) !== 0100000
        || ($private && ($before['mode'] & 0077) !== 0) || $before['size'] > 65536) {
        throw new RuntimeException('Invalid configuration file.');
    }
    $stream = @fopen($path, 'rb');
    if ($stream === false) {
        throw new RuntimeException('Configuration unavailable.');
    }
    try {
        $info = fstat($stream);
        if ($info === false || $info['dev'] !== $before['dev'] || $info['ino'] !== $before['ino']
            || $info['mode'] !== $before['mode'] || $info['size'] > 65536) {
            throw new RuntimeException('Configuration changed during opening.');
        }
        $raw = stream_get_contents($stream, 65537);
    } finally {
        fclose($stream);
    }
    if ($raw === false || strlen($raw) > 65536) {
        throw new RuntimeException('Invalid configuration size.');
    }
    return nexus_inventory_object($raw);
}

function nexus_inventory_manifest(string $directory): stdClass
{
    $m = nexus_inventory_config($directory . '/manifest.json', false);
    $names = ['operation', 'quantity_input', 'item_input', 'take_step', 'insert_step', 'stock_resource', 'stock_field'];
    $digests = ['dataset_id', 'definition_digest', 'seed_sha256'];
    if (!nexus_inventory_members($m, ['format', 'project_id', 'definition_version', 'scopes', ...$names, ...$digests])
        || $m->format !== 'nexuscore.laravel-inventory.v1' || !is_string($m->project_id)
        || preg_match('/\A[a-f0-9]{24}\z/', $m->project_id) !== 1 || !is_int($m->definition_version)
        || $m->definition_version < 1 || !is_array($m->scopes) || !array_is_list($m->scopes)
        || count($m->scopes) < 1 || count($m->scopes) > 8) {
        throw new RuntimeException('Invalid inventory manifest.');
    }
    foreach ($names as $field) {
        if (!nexus_inventory_name($m->{$field})) {
            throw new RuntimeException('Invalid inventory operation.');
        }
    }
    foreach ($digests as $field) {
        if (!is_string($m->{$field}) || preg_match('/\A[a-f0-9]{64}\z/', $m->{$field}) !== 1) {
            throw new RuntimeException('Invalid inventory identity.');
        }
    }
    foreach ($m->scopes as $scope) {
        if (!nexus_inventory_name($scope)) {
            throw new RuntimeException('Invalid inventory scope.');
        }
    }
    if ($m->item_input === $m->quantity_input || $m->take_step === $m->insert_step
        || count(array_unique($m->scopes, SORT_STRING)) !== count($m->scopes)) {
        throw new RuntimeException('Ambiguous inventory operation.');
    }
    return $m;
}

function nexus_inventory_grants(array $scopes): array
{
    $path = getenv('NEXUS_INVENTORY_KEYS_FILE');
    if ($path === false || $path === '') {
        throw new RuntimeException('Missing inventory grants.');
    }
    $grants = [];
    foreach (nexus_inventory_config($path, true) as $alias => $grant) {
        if (!nexus_inventory_name($alias) || !$grant instanceof stdClass || !nexus_inventory_members($grant, ['scope', 'token'])
            || !in_array($grant->scope, $scopes, true) || !is_string($grant->token)
            || preg_match('#\A[A-Za-z0-9._~+/=\-]{32,128}\z#', $grant->token) !== 1) {
            throw new RuntimeException('Invalid inventory grant.');
        }
        $digest = hash('sha256', $grant->token);
        if (isset($grants[$digest])) {
            throw new RuntimeException('Ambiguous inventory credential.');
        }
        $grants[$digest] = [$alias, $grant->scope];
    }
    return $grants;
}

/** Open an initialized private runtime database. A request cannot provision a database. */
function nexus_inventory_database(string $directory, string $dataset): PDO
{
    $path = getenv('NEXUS_INVENTORY_DB');
    clearstatcache(true);
    if ($path === false || !str_starts_with($path, '/') || realpath($path) !== $path
        || str_starts_with($path, rtrim($directory, '/') . '/')) {
        throw new RuntimeException('Invalid inventory path.');
    }
    $before = @lstat($path);
    $parent = @stat(dirname($path));
    if ($before === false || ($before['mode'] & 0170000) !== 0100000 || ($before['mode'] & 0077) !== 0
        || $before['nlink'] !== 1 || $parent === false || ($parent['mode'] & 0077) !== 0) {
        throw new RuntimeException('Inventory storage must be private.');
    }
    foreach (['-wal', '-shm', '-journal'] as $suffix) {
        $sidecar = @lstat($path . $suffix);
        // Another SQLite writer may unlink a rollback journal while lstat
        // reads its inode. Zero links means this observed inode has no name.
        if ($sidecar !== false && (($sidecar['mode'] & 0170000) !== 0100000
            || ($sidecar['mode'] & 0077) !== 0 || $sidecar['nlink'] > 1)) {
            throw new RuntimeException('Invalid journal file.');
        }
    }
    $db = new PDO('sqlite:' . $path, null, null, [
        PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
        PDO::SQLITE_ATTR_OPEN_FLAGS => PDO::SQLITE_OPEN_READWRITE,
    ]);
    $db->exec('PRAGMA busy_timeout=5000');
    $db->exec('PRAGMA trusted_schema=OFF');
    $db->exec('PRAGMA foreign_keys=ON');
    $db->exec('PRAGMA synchronous=FULL');
    $mode = $db->query('PRAGMA journal_mode')->fetchColumn();
    if (!in_array($mode, ['wal', 'delete', 'truncate', 'persist'], true)
        || $db->query('SELECT dataset_id FROM meta LIMIT 2')->fetchAll(PDO::FETCH_COLUMN) !== [$dataset]) {
        throw new RuntimeException('Invalid inventory database.');
    }
    clearstatcache(true, $path);
    $current = @lstat($path);
    if ($current === false || $before['dev'] !== $current['dev'] || $before['ino'] !== $current['ino']
        || $current['mode'] !== $before['mode']) {
        throw new RuntimeException('Inventory path changed.');
    }
    return $db;
}

/** Select the receipt layout against the transaction snapshot used by the caller. */
function nexus_inventory_receipt_table(PDO $db, string $dataset): string
{
    if ($db->query('SELECT dataset_id FROM meta LIMIT 2')->fetchAll(PDO::FETCH_COLUMN) !== [$dataset]) {
        throw new RuntimeException('The ledger belongs to a different release.');
    }
    $version = $db->query('PRAGMA user_version')->fetchColumn();
    if ($version === 0) {
        return 'receipts';
    }
    if ($version === 2 && $db->query(
        'SELECT target_dataset FROM inventory_migrations ORDER BY sequence DESC LIMIT 1'
    )->fetchColumn() === $dataset) {
        return 'inventory_receipts_v2';
    }
    throw new RuntimeException('Unsupported inventory ledger revision.');
}

function nexus_inventory_inputs(stdClass $m, string $raw): array
{
    if (strlen($raw) > 8192) {
        throw new NexusInventoryRefusal(413, 'request_too_large', 'The request exceeds the input size limit.');
    }
    try {
        $inputs = nexus_inventory_object($raw);
    } catch (JsonException | UnexpectedValueException) {
        throw new NexusInventoryRefusal(400, 'invalid_input', 'Inputs must match the operation definition.');
    }
    if (!nexus_inventory_members($inputs, [$m->item_input, $m->quantity_input])) {
        throw new NexusInventoryRefusal(400, 'invalid_input', 'Inputs must match the operation definition.');
    }
    $item = $inputs->{$m->item_input};
    $quantity = $inputs->{$m->quantity_input};
    if (!is_string($item) || preg_match('/\A[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\z/i', $item) !== 1
        || !is_int($quantity) || $quantity < 1) {
        throw new NexusInventoryRefusal(400, 'invalid_input', 'Inputs must match the operation definition.');
    }
    return [strtolower($item), $quantity];
}

function nexus_inventory_uuid(): string
{
    $bytes = random_bytes(16);
    $bytes[6] = chr((ord($bytes[6]) & 0x0f) | 0x40);
    $bytes[8] = chr((ord($bytes[8]) & 0x3f) | 0x80);
    return vsprintf('%s%s-%s-%s-%s-%s%s%s', str_split(bin2hex($bytes), 4));
}

function nexus_inventory_reserve(PDO $db, stdClass $manifest, string $digest, array $grant, string $key, string $item, int $qty): string
{
    // A migration or a grant change may commit while this request waits.
    $db->exec('BEGIN IMMEDIATE');
    try {
        $receipts = nexus_inventory_receipt_table($db, $manifest->dataset_id);
        if ((nexus_inventory_grants($manifest->scopes)[$digest] ?? null) !== $grant) {
            throw new NexusInventoryRefusal(403, 'forbidden', 'Operation access denied.');
        }
        [$actor, $scope] = $grant;
        $lookup = $db->prepare("SELECT r.scope, r.item_id, r.quantity, r.reservation_id,
                                       EXISTS(SELECT 1 FROM inventory i WHERE i.id = r.item_id AND i.scope = r.scope) AS item_in_scope
                                FROM $receipts r WHERE r.principal = ? AND r.idempotency_key = ?");
        $lookup->execute([$actor, $key]);
        $receipt = $lookup->fetch(PDO::FETCH_ASSOC);
        $lookup->closeCursor();
        if ($receipt !== false) {
            if ($receipt['scope'] !== $scope || $receipt['item_id'] !== $item || (int)$receipt['quantity'] !== $qty) {
                throw new NexusInventoryRefusal(409, 'idempotency_conflict', 'This key is bound to another request or scope.');
            }
            if ((int)$receipt['item_in_scope'] !== 1) {
                throw new NexusInventoryRefusal(409, 'condition_failed', 'Resource condition was not satisfied.');
            }
            $reservation = $receipt['reservation_id'];
        } else {
            $take = $db->prepare('UPDATE inventory SET units = units - :qty WHERE id = :item AND scope = :scope AND units >= :qty');
            $take->bindValue(':item', $item);
            $take->bindValue(':scope', $scope);
            $take->bindValue(':qty', $qty, PDO::PARAM_INT);
            $take->execute();
            if ($take->rowCount() !== 1) {
                throw new NexusInventoryRefusal(409, 'condition_failed', 'Resource condition was not satisfied.');
            }
            $reservation = nexus_inventory_uuid();
            $order = $db->prepare('INSERT INTO reservations(id, item_id, quantity, principal, scope) VALUES(?, ?, ?, ?, ?)');
            $order->execute([$reservation, $item, $qty, $actor, $scope]);
            $save = $db->prepare("INSERT INTO $receipts(principal, idempotency_key, scope, item_id, quantity, reservation_id)
                                  VALUES(?, ?, ?, ?, ?, ?)");
            $save->execute([$actor, $key, $scope, $item, $qty, $reservation]);
        }
        $db->exec('COMMIT');
        return $reservation;
    } catch (Throwable $error) {
        $db->exec('ROLLBACK');
        throw $error;
    }
}

function nexus_inventory_response(string $directory, string $method, string $uri, string $auth, string $idempotency, string $raw): array
{
    $headers = ['Content-Type' => 'application/json', 'Cache-Control' => 'no-store', 'X-Content-Type-Options' => 'nosniff'];
    try {
        [$path, $query] = array_pad(explode('?', $uri, 2), 2, '');
        $health = $path === '/healthz';
        if (!$health && !preg_match('#\A/v1/projects/([^/]+)/operations/([^/]+)\z#', $path, $route)) {
            throw new NexusInventoryRefusal(404, 'not_found', 'Unknown route.');
        }
        if ($method !== ($health ? 'GET' : 'POST') && !($health && $method === 'HEAD')) {
            $headers['Allow'] = $health ? 'GET, HEAD' : 'POST';
            throw new NexusInventoryRefusal(405, 'method_not_allowed', 'Unsupported request method.');
        }
        if (!$health && !preg_match('#\ABearer ([A-Za-z0-9._~+/=\-]{32,128})\z#i', $auth, $authorization)) {
            $headers['WWW-Authenticate'] = 'Bearer';
            throw new NexusInventoryRefusal(401, 'unauthorized', 'Supply a bearer credential.');
        }
        $m = nexus_inventory_manifest($directory);
        $grants = nexus_inventory_grants($m->scopes);
        if ($query !== '') {
            throw new NexusInventoryRefusal(400, 'invalid_input', 'This operation accepts no query parameters.');
        }
        if ($health) {
            $db = nexus_inventory_database($directory, $m->dataset_id);
            $db->beginTransaction();
            $receipts = nexus_inventory_receipt_table($db, $m->dataset_id);
            $db->query("SELECT i.id, i.scope, i.units, r.id, r.item_id, r.quantity, r.principal, r.scope,
                               k.principal, k.idempotency_key, k.scope, k.item_id, k.quantity, k.reservation_id
                        FROM inventory i, reservations r, $receipts k LIMIT 0")->closeCursor();
            $db->commit();
            return [200, $headers, $method === 'HEAD' ? '' : '{"status":"ok"}'];
        }
        $digest = hash('sha256', $authorization[1]);
        $grant = $grants[$digest] ?? null;
        if ($grant === null || $route[1] !== $m->project_id || $route[2] !== $m->operation) {
            throw new NexusInventoryRefusal(403, 'forbidden', 'Operation access denied.');
        }
        if (!preg_match('/\A[A-Za-z0-9._~\-]{1,128}\z/', $idempotency)) {
            throw new NexusInventoryRefusal(400, 'invalid_input', 'Supply one valid Idempotency-Key.');
        }
        [$item, $quantity] = nexus_inventory_inputs($m, $raw);
        $db = nexus_inventory_database($directory, $m->dataset_id);
        $id = nexus_inventory_reserve($db, $m, $digest, $grant, $idempotency, $item, $quantity);
        $headers['Nexus-Definition-Version'] = (string)$m->definition_version;
        return [200, $headers, json_encode(['steps' => [$m->take_step => $item, $m->insert_step => $id]], JSON_THROW_ON_ERROR)];
    } catch (NexusInventoryRefusal $error) {
        $status = $error->status;
        $code = $error->kind;
        $message = $error->getMessage();
    } catch (Throwable) {
        $status = 503;
        $code = 'inventory_unavailable';
        $message = 'The inventory service is unavailable.';
    }
    $body = json_encode(['error' => ['code' => $code, 'message' => $message]], JSON_THROW_ON_ERROR);
    return [$status, $headers, $method === 'HEAD' ? '' : $body];
}
