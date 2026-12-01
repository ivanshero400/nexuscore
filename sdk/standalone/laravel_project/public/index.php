<?php

declare(strict_types=1);

use Illuminate\Http\Request;

ini_set('display_errors', '0');

try {
    // Laravel's normal Request::capture() can decode JSON before dispatch.
    // Bound the stream first, including requests that omit Content-Length.
    $raw = file_get_contents('php://input', false, null, 0, 65537);
    if ($raw === false) {
        throw new RuntimeException();
    }
    if (strlen($raw) > 65536 || (int) ($_SERVER['CONTENT_LENGTH'] ?? 0) > 65536) {
        http_response_code(413);
        header('Content-Type: application/json');
        header('Cache-Control: no-store');
        header('X-Content-Type-Options: nosniff');
        echo '{"error":{"code":"request_too_large","message":"The request exceeds the request limit."}}';
        return;
    }
    require dirname(__DIR__).'/vendor/autoload.php';
    $application = require dirname(__DIR__).'/bootstrap/app.php';
    $application->handleRequest(new Request([], [], [], [], [], $_SERVER, $raw));
} catch (Throwable $exception) {
    http_response_code(503);
    header('Content-Type: application/json');
    header('Cache-Control: no-store');
    header('X-Content-Type-Options: nosniff');
    echo '{"error":{"code":"project_unavailable","message":"The project service could not start."}}';
}
