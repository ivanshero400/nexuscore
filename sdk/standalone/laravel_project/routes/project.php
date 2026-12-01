<?php

use App\Http\Controllers\ProjectController;
use Illuminate\Support\Facades\Route;

Route::get('healthz', ProjectController::class)->name('project.health');
Route::match(['get', 'post'], 'v1/projects/{project}/data/{resource}', ProjectController::class)->name('project.collection');
Route::match(['get', 'patch', 'delete'], 'v1/projects/{project}/data/{resource}/{id}', ProjectController::class)->name('project.record');
Route::post('v1/projects/{project}/query', ProjectController::class)->name('project.query');
Route::fallback(ProjectController::class);
