<?php

use App\Http\Controllers\InventoryController;
use Illuminate\Support\Facades\Route;

Route::get('healthz', InventoryController::class)->name('inventory.health');
Route::post('v1/projects/{project}/operations/{operation}', InventoryController::class)->name('inventory.reserve');
Route::fallback(InventoryController::class);
