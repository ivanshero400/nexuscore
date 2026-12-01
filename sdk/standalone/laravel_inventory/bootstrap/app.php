<?php

use Illuminate\Foundation\Application;
use Illuminate\Foundation\Configuration\Exceptions;
use Symfony\Component\HttpKernel\Exception\HttpExceptionInterface;

return Application::configure(basePath: dirname(__DIR__))
    ->withRouting(using: static function (): void {
        require base_path('routes/inventory.php');
    })
    ->withExceptions(static function (Exceptions $exceptions): void {
        $exceptions->render(static function (Throwable $exception) {
            $status = $exception instanceof HttpExceptionInterface ? $exception->getStatusCode() : 500;
            [$code, $message] = match ($status) {
                404 => ['not_found', 'The requested resource could not be found.'],
                405 => ['method_not_allowed', 'The request method is not supported.'],
                413 => ['request_too_large', 'The request exceeds the operation limit.'],
                default => ['request_failed', 'The operation could not be completed.'],
            };
            $response = response()->json(['error' => ['code' => $code, 'message' => $message]], $status)
                ->header('Cache-Control', 'no-store')->header('X-Content-Type-Options', 'nosniff');
            if ($status === 405 && isset($exception->getHeaders()['Allow'])) {
                $response->header('Allow', $exception->getHeaders()['Allow']);
            }
            return $response;
        });
    })
    ->create();
