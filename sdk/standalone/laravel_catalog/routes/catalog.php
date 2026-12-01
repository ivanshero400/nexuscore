<?php

use App\Http\Controllers\CatalogController;
use Illuminate\Support\Facades\Route;

Route::any('healthz', CatalogController::class)->name('catalog.health');
Route::any('v1/projects/{project}/data/{resource}/{record?}', CatalogController::class)->name('catalog.records');
Route::fallback(CatalogController::class);
