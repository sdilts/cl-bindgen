typedef struct foo {
	int a;
} foo_type;

void do_someting(foo_type p);

typedef int FunctionThing(const void *thing, int data);

int function_with_thing(FunctionThing *fn);

typedef struct { int id; } widget_type, widget_alias;
typedef union { int count; float real; } value_type;
