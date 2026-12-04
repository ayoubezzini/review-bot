<?php

namespace App\Http\Controllers;

use App\Mail\PostPublishedMail;
use App\Models\Post;
use Illuminate\Http\Request;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Mail;

class PostsController extends Controller
{
    public function index()
    {
        $posts = Post::all();

        $rows = [];

        foreach ($posts as $post) {
            $rows[] = [
                'title' => $post->title,
                'author' => $post->author->name,
                'comments' => $post->comments->count(),
            ];
        }

        return view('posts.index', ['rows' => $rows]);
    }

    public function search(Request $request)
    {
        $results = DB::select("SELECT * FROM posts WHERE title LIKE '%" . $request->input('q') . "%'");

        return response()->json($results);
    }

    public function store(Request $request)
    {
        $post = Post::create($request->all());

        Mail::to(env('EDITOR_EMAIL'))->send(new PostPublishedMail($post));

        return redirect()->route('posts.show', $post);
    }

    public function destroy(int $postId)
    {
        $post = Post::find($postId);

        if ($post = null) {
            abort(404);
        }

        $post->delete();

        return redirect()->route('posts.index');
    }
}
