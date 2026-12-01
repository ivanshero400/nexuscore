<?php

use Illuminate\Foundation\Application;
use Illuminate\Foundation\Configuration\Exceptions;
use Illuminate\Http\Request;
use Symfony\Component\HttpKernel\Exception\HttpExceptionInterface;

return Application::configure(basePath: dirname(__DIR__))
    ->withRouting(using: static function (): void {
        require base_path('routes/catalog.php');
    })
    ->withExceptions(static function (Exceptions $exceptions): void {
        $exceptions->render(static function (Throwable $exception, Request $request) {
            $status = $exception instanceof HttpExceptionInterface ? $exception->getStatusCode() : 500;
            [$code, $message] = match ($status) {
                404 => ['not_found', 'Resource not found.'],
                405 => ['method_not_allowed', 'The catalog supports reads only.'],
                default => ['request_failed', 'The catalog could not complete the request.'],
            };

            return response()->json(['error' => ['code' => $code, 'message' => $message]], $status)
                ->header('Cache-Control', 'no-store');
        });
    })
    ->create();
