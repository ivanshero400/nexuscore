<?php

declare(strict_types=1);

function project_cursor_key(PDO $db): string
{
    $key = $db->query('SELECT key FROM nexus_query_cursor WHERE singleton = 1')->fetchColumn();
    if (!is_string($key) || strlen($key) !== 32) {
        throw new RuntimeException('The database cursor key is unavailable.');
    }
    return $key;
}

// Object member order is immaterial; array order selects fields, filters and includes.
function project_cursor_canonical(mixed $value): mixed
{
    if (is_array($value)) {
        return array_map('project_cursor_canonical', $value);
    }
    if ($value instanceof stdClass) {
        $members = get_object_vars($value);
        ksort($members, SORT_STRING);
        return (object)array_map('project_cursor_canonical', $members);
    }
    return $value;
}

function project_cursor_binding(string $manifestSha, string $digest, string $role, stdClass $body): string
{
    $query = clone $body;
    unset($query->cursor);
    if (($query->limit ?? 0) === 0) {
        $query->limit = 25;
    }
    $context = ['nexuscore.laravel.query.v1', $manifestSha, $digest, $role, project_cursor_canonical($query)];
    return hash('sha256', json_encode($context, JSON_THROW_ON_ERROR | JSON_PRESERVE_ZERO_FRACTION), true);
}

function project_cursor_base64(string $bytes): string
{
    return rtrim(strtr(base64_encode($bytes), '+/', '-_'), '=');
}

function project_cursor_invalid(): never
{
    throw new ProjectRequestError(400, 'invalid_cursor', 'Start a new query. The cursor expired or does not match this request.');
}

function project_seal_cursor(string $key, string $binding, string $after, ?int $now = null): string
{
    if (strlen($key) !== 32 || !preg_match('/\A[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\z/', $after)) {
        throw new RuntimeException('Invalid cursor state.');
    }
    $nonce = random_bytes(12);
    $payload = pack('J', ($now ?? time()) + 900) . $after;
    $encrypted = openssl_encrypt($payload, 'aes-256-gcm', $key, OPENSSL_RAW_DATA, $nonce, $tag, $binding, 16);
    if ($encrypted === false || strlen($tag) !== 16) {
        throw new RuntimeException('Could not issue a cursor.');
    }
    return project_cursor_base64($nonce . $encrypted . $tag);
}

function project_open_cursor(string $key, string $binding, string $token, ?int $now = null): string
{
    // 12 nonce bytes + 44 payload bytes + 16 tag bytes = 96 base64url characters.
    if (strlen($key) !== 32) {
        throw new RuntimeException('Invalid cursor key.');
    }
    if (strlen($token) !== 96 || !preg_match('/\A[A-Za-z0-9_-]+\z/', $token)) {
        project_cursor_invalid();
    }
    $bytes = base64_decode(strtr($token, '-_', '+/'), true);
    if ($bytes === false || project_cursor_base64($bytes) !== $token) {
        project_cursor_invalid();
    }
    $payload = openssl_decrypt(substr($bytes, 12, 44), 'aes-256-gcm', $key, OPENSSL_RAW_DATA,
        substr($bytes, 0, 12), substr($bytes, -16), $binding);
    if ($payload === false || strlen($payload) !== 44 || ($now ?? time()) >= unpack('Jexpiry', $payload)['expiry']) {
        project_cursor_invalid();
    }
    return substr($payload, 8);
}
